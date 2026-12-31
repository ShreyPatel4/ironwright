"""The fields a person set for a fixed width file, and the lines they set them by.

No rule can see where one text field ends and the next begins, so the profiler's guess is a
start and a copybook is the truth. The fields travel in the profile job's params, and the
profile, the proposal and the silver draft are then made from them as from a guess.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from .. import workspaces_tenant as wt
from ..config import FILE_NAME, safe_child
from ..legacy import fixed_header_record, fixed_trailer_record
from . import uploads
from .profiler import _LINE_END, _MAX_TRAILER, _MIN_FIXED_SHARE, _decode

SAMPLE_LINES = 8
MAX_FIELDS = 400  # drafting slows down faster than the columns grow, and a copybook stays under this
_READ = 1024 ** 2  # enough to know the record length, and small enough for a request


class LayoutError(ValueError):
    """The fields cannot be used, in words for the person who set them."""


def _records(org_id: str, upload_id: str, name: str) -> tuple[list[str], int]:
    """(the lines that look like records, their length). No lines when they share no length."""
    folder = uploads.upload_dir(org_id, upload_id)
    if name not in [f["name"] for f in uploads.manifest(org_id, upload_id)["files"]]:
        raise FileNotFoundError(name)
    with open(safe_child(folder, name, pattern=FILE_NAME), "rb") as fh:
        raw = fh.read(_READ + 1)
    cut = len(raw) > _READ
    text = _decode(raw[:_READ], cut)[0]
    if cut:
        text = text[:text.rfind("\n") + 1]
    lines = [ln for ln in _LINE_END.split(text) if ln.strip()]
    length, hits = Counter(map(len, lines)).most_common(1)[0] if lines else (0, 0)
    start, end = 0, len(lines)  # a header or a trailer record may be shorter than the rest
    while start < min(_MAX_TRAILER, end) and len(lines[start]) != length:
        start += 1
    while end > max(start, len(lines) - _MAX_TRAILER) and len(lines[end - 1]) != length:
        end -= 1
    if hits < 2 or hits / (end - start) < _MIN_FIXED_SHARE:
        return [], 0
    return [ln for ln in lines if not fixed_header_record(ln, length) and not fixed_trailer_record(ln, length)], length


def cuttable(org_id: str, upload_id: str, name: str) -> bool:
    """Could a person cut this file by position? A name like SMITH,J makes one look like a CSV."""
    return _records(org_id, upload_id, name)[1] > 1


def sample(org_id: str, upload_id: str, name: str) -> dict[str, Any]:
    lines, length = _records(org_id, upload_id, name)
    return {"file": name, "length": length, "lines": lines[:SAMPLE_LINES]}


def checked(org_id: str, upload_id: str, layouts: Any) -> dict[str, list[dict[str, Any]]]:
    """{file: its fields in line order}, or LayoutError. It comes from a client, by the
    route or by POST /jobs, so the job asks again."""
    if not isinstance(layouts, dict):
        raise LayoutError("layouts: expected {file: [fields]}")
    out = {}
    known = {f["name"] for f in uploads.manifest(org_id, upload_id)["files"]}
    for name, fields in layouts.items():
        if name not in known:
            raise LayoutError("layouts: names a file this upload does not have")
        if isinstance(fields, list) and len(fields) > MAX_FIELDS:
            raise LayoutError(f"{name}: at most {MAX_FIELDS} fields")
        try:
            wt._fixed_layout({"fields": fields}, [], name)
        except wt.WorkspaceError as e:
            raise LayoutError(str(e)) from e
        _, length = _records(org_id, upload_id, name)
        if not length:
            raise LayoutError(f"{name}: the lines do not share one length, so I cannot cut them into fields")
        for f in fields:
            if f["start"] + f["width"] > length:
                raise LayoutError(f"{name}: {f['name']} ends after the line does. A line has {length} characters")
        out[name] = sorted(({k: f[k] for k in ("name", "start", "width")} for f in fields), key=lambda f: f["start"])
    return out
