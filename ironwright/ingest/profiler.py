"""What is in an uploaded file: layout, types, nulls, keys and joins.

Deterministic and rule based. No LLM, no randomness, no clock, no set order in
the output, so a golden file can pin it. Every guess carries a confidence and a
reason, and reasons carry counts and rule names only, never cell text: samples
are the one place tenant values appear, and they are capped. Samples are never
sent to an LLM unless fenced (`llm.untrusted`).

Limits, on purpose: EBCDIC is refused at the door, candidate keys are single
columns, and two abutting text fields with no gutter read as one field. The user
approves the layout, so a merged field is visible and cheap to fix.
"""
from __future__ import annotations

import codecs
import csv
import difflib
import io
import json
import re
import unicodedata
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

import yaml

from ..config import FILE_NAME, safe_child, write_private
from ..legacy import (
    RECORD_TRAILER as _RECORD_TRAILER,
)
from ..legacy import (
    TRAILER_CELL as _TRAILER,
)
from ..legacy import (
    _column_name,
    csv_header_record,
    csv_trailer_record,
    declared_rows,
    empty_trailing_columns,
    fixed_header_record,
    fixed_trailer_record,
)
from . import uploads
from .propose import propose

MAX_ROWS = 200_000
MAX_BYTES = 64 * 1024 ** 2
MAX_FILES = 200
_SAMPLES = 5
_SAMPLE_CHARS = 64
_JOIN_VALUES = 5_000
_SNIFF_LINES = 200
_MAX_TRAILER = 3
_MAX_BAD_LINES = 20
_NAME_CHARS = 40
_BOUNDARY_SAMPLE = 20_000
_LINE_END = re.compile(r"\r\n|\n|\r")

_DELIMITERS = (",", "\t", "|", ";")
_MIN_DELIMITER_SHARE = 0.8
_MIN_FIXED_SHARE = 0.8
_ZERO_PAD_RUN = 3
_MIN_JOIN_OVERLAP = 0.5
_MIN_NAME_SCORE = 0.8

NULL_TOKENS = {"", "null", "n/a", "0000-00-00"}
_BOOL_PAIRS = ({"y", "n"}, {"yes", "no"}, {"t", "f"}, {"true", "false"})
_INT = re.compile(r"[+-]?\d+")
_DECIMAL = re.compile(r"[+-]?(\d*)\.(\d+)")
# The silver cast runs these two patterns as SQL, so what I count here is what it reads. A
# leading zero is an id, and a comma has to group by three: €12,50 is a decimal comma.
MONEY = r"(?:[+-]?[$€£]?|[$€£][+-])(0|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)(?:\.([0-9]+))?"
NUMBER = r"[+-]?(0|[1-9][0-9]*)(?:\.([0-9]+))?"
_MONEY, _NUMBER = re.compile(MONEY), re.compile(NUMBER)
_MONEY_SYMBOLS = "$€£"
# A cleaning cast may lose this share of the values and no more. They read as null in silver.
_MIN_CAST_COVER = 0.95
# The widest value seen is no promise about the next extract, and a cast that overflows reads as null.
_CLEANED_PRECISION = 18
_INT64_DIGITS = 19
_INT64_MAX = 2 ** 63 - 1
_MAX_PRECISION = 38
_DATE_NAME = re.compile(r"(^|_)(date|dt|day)(_|$)")
_KEY_NAME = re.compile(r"(^|_)(id|key|nbr|no|num|number|code)$")
_KEY_SUFFIX = re.compile(r"_(id|key|nbr|no|num|number|code)$")
_GENERATED_NAME = re.compile(r"(field|col)_\d+")
_TRAILING_NUMBER = re.compile(r"_?\d+$")
_PADDED = re.compile(r"[/.-]\s")  # 1/ 4/2026: Python reads it, and the SQL that has to does not
_NAME_WITH_UNIT = re.compile(r"[A-Za-z_][\w .#/()$€£-]*")
_HEADER_CELL = re.compile(r"[A-Za-z_][\w .#/()-]*")

# Earlier wins a tie. Month first over day first is a choice, and the column says so.
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%d/%m/%y", "%m-%d-%Y",
                 "%d-%m-%Y", "%d.%m.%Y", "%d-%b-%Y", "%b %d, %Y", "%B %d, %Y")
_COMPACT_DATE = "%Y%m%d"
_ORDER_PAIRS = {"%m/%d/%Y": "%d/%m/%Y", "%m/%d/%y": "%d/%m/%y", "%m-%d-%Y": "%d-%m-%Y"}
_TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M",
                      "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M")
_RESERVED = {"select", "from", "where", "group", "order", "by", "table", "join", "on", "and", "or", "not",
             "null", "case", "when", "then", "else", "end", "as", "in", "is", "limit", "union", "all",
             "distinct", "default", "primary", "check", "user", "month", "year", "day", "hour", "minute",
             "second", "date", "time", "timestamp"}


# ----------------------------------------------------------------- names


def snake(raw: str, fallback: str) -> str:
    """A safe identifier from tenant text. Only [a-z0-9_] survives, so a header
    can never carry markup, a citation or a link into anything built from it."""
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", raw)
    s = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:_NAME_CHARS].strip("_")
    if not s:
        return fallback
    if s[0].isdigit():
        s = f"c_{s}"[:_NAME_CHARS]
    return f"{s}_" if s in _RESERVED else s


# Letters that Unicode does not take apart into a plain letter and a mark.
_FOLDS = str.maketrans({"ß": "ss", "ẞ": "SS", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O",
                        "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "TH", "ı": "i",
                        "™": " ", "℠": " "})  # or a brand name would end in tm


def fold(raw: str) -> str:
    """Accented Latin letters as plain ones. Other scripts pass through."""
    apart = unicodedata.normalize("NFKD", raw.translate(_FOLDS))
    return "".join(c for c in apart if not unicodedata.category(c).startswith("M"))


def _readable_names(names: list[str], sources: list[str]) -> list[str | None]:
    """A better name for each column whose header lost letters: Prïce is pr_ce in bronze and
    price reads better. Only a suggestion, and silver is where it lands. Bronze names stay as
    they are, because a name that depends on the headers around it can change its column from
    one file to the next."""
    better = [snake(fold(s), n) if fold(s) != s else n for n, s in zip(names, sources)]
    taken = Counter(better) + Counter(names)
    return [b if b != n and taken[b] == 1 else None for b, n in zip(better, names)]


def unique_names(names: Iterable[str]) -> list[str]:
    seen: Counter[str] = Counter()
    out = []
    for n in names:
        seen[n] += 1
        out.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
    return out


# --------------------------------------------------------------- decoding


def _decode(raw: bytes, cut: bool) -> tuple[str, str, float, str]:
    """(text, codec, confidence, reason). A file cut at a byte cap may end mid
    character, so the decoder is told not to expect a clean end."""
    for bom, enc in ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                     (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if raw.startswith(bom):
            return (codecs.getincrementaldecoder(enc)().decode(raw, final=not cut), enc, 1.0,
                    f"The file starts with a {enc} byte order mark.")
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(raw, final=not cut)
    except UnicodeDecodeError:
        pass
    else:
        if raw.isascii():
            return text, "utf-8", 0.9, "Every byte is ASCII, which UTF-8 reads the same way."
        return text, "utf-8", 0.99, "The non-ASCII bytes form valid UTF-8."
    try:
        return raw.decode("cp1252"), "cp1252", 0.6, "Not valid UTF-8. Every byte is defined in cp1252, a common Windows export."
    except UnicodeDecodeError:
        return raw.decode("latin-1"), "latin-1", 0.4, "Not valid UTF-8 or cp1252. latin-1 reads anything, so check the accents."


# ----------------------------------------------------------- type inference


def _parse(value: str, fmt: str, first: int = 1900, last: int = 2100) -> bool:
    if _PADDED.search(value):
        return False
    try:
        return first <= datetime.strptime(value, fmt).year <= last  # noqa: DTZ007 - shape check, no time zone in play
    except ValueError:
        return False


def _greedy_cover(counts: Counter[str], formats: Iterable[str], *years: int) -> tuple[dict[str, int], set[str]]:
    """(the formats that explain the most values, the values none explain). Greedy by
    rows covered, list order breaking a tie."""
    fits = {f: {v for v in counts if _parse(v, f, *years)} for f in formats}
    left = set(counts)
    out: dict[str, int] = {}
    while left:
        best = max(fits, key=lambda f: sum(counts[v] for v in fits[f] & left))
        got = fits[best] & left
        if not got:
            break
        out[best] = sum(counts[v] for v in got)
        left -= got
    return out, left


def _cover(counts: Counter[str], formats: Iterable[str]) -> dict[str, int] | None:
    """Fewest formats that explain every value. None when some value fits no format."""
    found, left = _greedy_cover(counts, formats)
    return None if left else found


def _lost(unparsed: int) -> str:
    if not unparsed:
        return ""
    return f" {unparsed} {'value does' if unparsed == 1 else 'values do'} not fit, and would read as null in silver."


def _temporal(counts: Counter[str], name: str) -> dict[str, Any] | None:
    # One unparseable value among the first few settles it without trying the rest.
    head = Counter(dict(list(counts.items())[:20]))
    date_formats = list(_DATE_FORMATS)
    if _DATE_NAME.search(name):
        date_formats.append(_COMPACT_DATE)
    for kind, formats in (("date", date_formats), ("timestamp", _TIMESTAMP_FORMATS)):
        if _cover(head, formats) is None:
            continue
        found = _cover(counts, formats)
        if found is None:
            continue
        total = sum(found.values())
        fmt = max(found, key=lambda f: (found[f], -list(formats).index(f)))
        out: dict[str, Any] = {"type": kind, "format": fmt, "formats": found}
        alt = _ORDER_PAIRS.get(fmt)
        if len(found) > 1:
            out["cleaning"] = {"kind": "date_formats", "covers": 1.0, "unparsed": 0}
            out["confidence"] = round(found[fmt] / total, 4)
            out["reason"] = f"Every value parses, but under {len(found)} formats. The dominant one holds this share of the rows."
        elif alt and all(_parse(v, alt) for v in counts):
            out["ambiguous_with"] = alt
            out["confidence"] = 0.5
            out["reason"] = "Every value fits month first and day first. I picked month first. Check this one."
        else:
            out["confidence"] = 0.95
            out["reason"] = f"Every value parses as a {kind} in one format."
        return out
    return None


MIN_YEAR = 1000  # 9999-12-31 is how many systems say "no end", and year 26 is a misread 2026


def _date_share(counts: Counter[str], name: str) -> tuple[dict[str, int], set[str]] | None:
    """({date format: values it explains}, the values left over), for a column where some
    values are dates and some are not. None when a sample says
    it is not worth trying them all."""
    formats = [*_DATE_FORMATS, _COMPACT_DATE] if _DATE_NAME.search(name) else list(_DATE_FORMATS)
    values = list(counts)
    picked = {**dict(counts.most_common(20)), **{v: counts[v] for v in values[::len(values) // 200 + 1]}}
    sample = Counter(picked)
    left = _greedy_cover(sample, [*formats, *_TIMESTAMP_FORMATS], MIN_YEAR, 9999)[1]
    # By rows and by distinct values: one repeated "tbd" can outweigh a column of dates.
    if 2 * sum(sample[v] for v in left) > sum(sample.values()) and 2 * len(left) > len(sample):
        return None
    return _greedy_cover(counts, formats, MIN_YEAR, 9999)


def _partly_temporal(found: dict[str, int], total: int, kind: str = "date") -> dict[str, Any] | None:
    """Almost every value is a date. The few that are not read as null in silver, and
    the decision says how many, so a human can refuse the cast."""
    formats = [*_DATE_FORMATS, _COMPACT_DATE, *_TIMESTAMP_FORMATS]
    covered = sum(found.values())
    if not found or covered / total < _MIN_CAST_COVER:
        return None
    fmt = max(found, key=lambda f: (found[f], -formats.index(f)))
    unparsed = total - covered
    return {"type": kind, "format": fmt, "formats": found,
            "cleaning": {"kind": "date_formats", "covers": round(covered / total, 4), "unparsed": unparsed},
            "confidence": round(found[fmt] / total, 4),
            "reason": f"{covered} of {total} values parse as a {kind}, under {len(found)} format{'' if len(found) == 1 else 's'}.{_lost(unparsed)}"}


def _amounts(counts: Counter[str], pattern: re.Pattern[str]) -> tuple[int, int, int]:
    """(values that read as an amount, widest whole part, widest scale)."""
    fits = {v: m for v in counts if (m := pattern.fullmatch(v))}
    return (sum(counts[v] for v in fits),
            max((len(m.group(1).replace(",", "")) for m in fits.values()), default=0),
            max((len(m.group(2) or "") for m in fits.values()), default=0))


def _has_symbol(counts: Counter[str]) -> bool:
    return any(s in v for v in counts for s in _MONEY_SYMBOLS if _MONEY.fullmatch(v))


def _currency(counts: Counter[str]) -> dict[str, Any] | None:
    """Money with a symbol somewhere in the column. With no symbol, a comma could be a
    decimal comma, so 1,234 stays a string. A leading zero means an id, as it does in _numeric."""
    total = sum(counts.values())
    covered, whole, scale = _amounts(counts, _MONEY)
    if not _has_symbol(counts) or covered / total < _MIN_CAST_COVER or whole + scale > _MAX_PRECISION:
        return None
    unparsed = total - covered
    return {"type": f"decimal({max(_CLEANED_PRECISION, whole + scale)},{scale})",
            "cleaning": {"kind": "currency", "covers": round(covered / total, 4), "unparsed": unparsed},
            "confidence": round(0.85 * covered / total, 4),
            "reason": f"{covered} of {total} values read as money once the symbol and the commas go.{_lost(unparsed)}"}


def _numeric(values: list[str]) -> dict[str, Any] | None:
    int_digits = scale = 0
    is_decimal = False
    for v in values:
        body = v.lstrip("+-")
        m = _DECIMAL.fullmatch(v)
        if m:
            is_decimal = True
            whole, frac = m.group(1), m.group(2)
        elif _INT.fullmatch(v):
            whole, frac = body, ""
        else:
            return None
        if len(whole) > 1 and whole[0] == "0":
            return {"type": "string", "confidence": 0.9,
                    "reason": "Numbers with leading zeros stay strings. The zeros may mean something, as in an id or a UPC. Cast it later if it is a quantity."}
        int_digits = max(int_digits, 0 if whole == "0" else len(whole))
        scale = max(scale, len(frac))
    if is_decimal:
        if int_digits + scale > _MAX_PRECISION:
            return None
        return {"type": f"decimal({int_digits + scale},{scale})", "confidence": 0.95,
                "reason": "Every value is a plain number with a decimal point in some rows. Precision and scale are the widest seen."}
    # The length check comes first: int() raises past 4300 digits.
    if int_digits > _INT64_DIGITS or any(abs(int(v)) > _INT64_MAX for v in values):
        return None
    return {"type": "int", "confidence": 0.95, "reason": "Every value is a whole number with no leading zeros."}


def _nearly(counts: Counter[str], name: str, share: tuple[dict[str, int], set[str]] | None) -> dict[str, Any] | None:
    """The type most values have, in a column I keep as text. Too many do not fit for me to
    cast it, so I say what I saw, and a human who picks that type on Map gets a cast that
    reads these values and no others."""
    total = sum(counts.values())
    if share:
        dates, left = share
        times = _greedy_cover(Counter({v: counts[v] for v in counts if v in left}), _TIMESTAMP_FORMATS, MIN_YEAR, 9999)[0]
        fits = sum(dates.values()) + sum(times.values())
        if 2 * fits > total:
            return {"type": "timestamp" if times else "date", "kind": "date_formats", "formats": {**dates, **times},
                    "fits": fits, "of": total}
    if _KEY_NAME.search(name):
        return None  # an id that is often digits is still an id
    symbol = _has_symbol(counts)
    fits, whole, scale = _amounts(counts, _MONEY if symbol else _NUMBER)
    if 2 * fits <= total or fits == total or whole + scale > _MAX_PRECISION:
        return None
    if symbol or scale or whole >= _INT64_DIGITS:
        return {"type": f"decimal({max(_CLEANED_PRECISION, whole + scale)},{scale})",
                "kind": "currency" if symbol else "number", "fits": fits, "of": total}
    return {"type": "int", "kind": "number", "fits": fits, "of": total}


def _kept_as_text(near: dict[str, Any]) -> str:
    fits, total, rest = near["fits"], near["of"], near["of"] - near["fits"]
    n = len(near.get("formats") or ())
    what = {"date_formats": f"parse as a {near['type']}, under {n} format{'' if n == 1 else 's'}",
            "currency": "read as money once the symbol and the commas go"}.get(near["kind"], "are plain numbers")
    out = (f"{fits} of {total} values {what}. The other {rest} {'does' if rest == 1 else 'do'} not, so I keep the text. "
           f"Choose {near['type']} on Map and {'that one reads' if rest == 1 else f'those {rest} read'} as null in silver.")
    if any(f in _ORDER_PAIRS or f in _ORDER_PAIRS.values() for f in near.get("formats") or ()):
        out += " A date that fits month first and day first would read as month first."
    return out


def _infer(counts: Counter[str], name: str) -> dict[str, Any]:
    values = list(counts)
    if not values:
        return {"type": "string", "confidence": 0.2, "reason": "Every value is null, so there is nothing to infer from."}
    lowered = {v.lower() for v in values}
    if lowered in _BOOL_PAIRS:
        return {"type": "bool", "confidence": 0.9, "reason": "Exactly one true and false spelling, both seen. 0 and 1 stay int, I do not guess a flag."}
    # Eight digits read as a date only under a date-like name, so this runs first.
    temporal = _temporal(counts, name)
    if temporal:
        return temporal
    amount = _numeric(values) or _currency(counts)
    if amount:
        return amount
    share = _date_share(counts, name)
    mostly = _partly_temporal(share[0], sum(counts.values())) if share else None
    if mostly:
        return mostly
    near = _nearly(counts, name, share)
    if near and "formats" in near:  # days and times in one column
        mostly = _partly_temporal(near["formats"], near["of"], near["type"])
        if mostly:
            return mostly
    if near:
        return {"type": "string", "confidence": 0.8, "near": near, "reason": _kept_as_text(near)}
    return {"type": "string", "confidence": 0.8, "reason": "Some values fit no narrower type, so string keeps every byte."}


def _normal(value: str) -> str:
    """001001 and 1001 are the same id when one system pads and the other does not."""
    return (value.lstrip("0") or "0") if value.isdigit() else value


def _bucket(value: str) -> int:
    return zlib.crc32(value.encode("utf-8", "surrogatepass"))


def _join_sample(values: Iterable[str]) -> tuple[int, set[str]]:
    """(k, the values whose hash has k low zero bits). A cap by hash, not by first
    seen: two files in different row orders still hold the same slice of the ids,
    and two columns compare fairly once both are cut to the larger k."""
    kept, k = {_normal(v) for v in values}, 0
    while len(kept) > _JOIN_VALUES:
        k += 1
        kept = {v for v in kept if _bucket(v) % (1 << k) == 0}
    return k, kept


def _profile_column(name: str, source: str, cells: list[str]) -> tuple[dict[str, Any], tuple[int, set[str]]]:
    null_tokens: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    for raw in cells:
        v = raw.strip()
        if v.lower() in NULL_TOKENS:
            null_tokens[v] += 1
        else:
            counts[v] += 1
    rows, nulls, present = len(cells), sum(null_tokens.values()), sum(counts.values())
    out = {"name": name, "source_name": source[:_SAMPLE_CHARS], "nulls": nulls,
           "null_rate": round(nulls / rows, 4) if rows else 0.0,
           "null_tokens": dict(sorted(null_tokens.items())), "distinct": len(counts),
           "distinct_ratio": round(len(counts) / present, 4) if present else 0.0,
           "samples": [v[:_SAMPLE_CHARS] for v in list(counts)[:_SAMPLES]],
           **_infer(counts, name)}
    return out, _join_sample(counts)


# ----------------------------------------------------------------- headers


def _reads_as_names(cells: list[str], cell: re.Pattern[str] = _HEADER_CELL) -> bool:
    return (all(cell.fullmatch(fold(c)) for c in cells)
            and len({c.lower() for c in cells}) == len(cells))


def _is_header(first: list[str], rest: list[list[str]]) -> tuple[bool, float, str]:
    """Is the first row names rather than data? Strong when a typed column sits
    under a cell that does not fit the type. Weak when everything is text."""
    if not rest:
        return False, 0.5, "There is one row, so I read it as data."
    cells = [c.strip() for c in first]
    if any(_numeric([c]) or _currency(Counter([c])) for c in cells if c):
        return False, 0.9, "The first row holds a number, so it is data."
    if any(_temporal(Counter([c]), "date") for c in cells if c):
        return False, 0.9, "The first row holds a date, so it is data."
    while cells and not cells[-1]:  # a header that ends in a delimiter is still a header
        cells.pop()
    for i, c in enumerate(cells):
        below = Counter(r[i].strip() for r in rest if i < len(r) and r[i].strip().lower() not in NULL_TOKENS)
        under = _infer(below, "") if c and below else {"type": "string"}
        if under["type"] != "string":
            return True, 0.95, "The first row is text above a column of typed values."
        if "near" in under and _reads_as_names(cells, _NAME_WITH_UNIT):
            return True, 0.8, "The first row reads like names above a column where most values share a type."
    if _reads_as_names(cells):
        return True, 0.6, "Every column is text, so this is weaker: the first row looks like distinct names."
    return False, 0.6, "The first row does not look like distinct names."


def _column_names(first: list[str], header: bool, width: int, *, reader: bool = False) -> tuple[list[str], list[str]]:
    """`reader`: a delimited file's spec has to carry the names bronze reads from its header
    (contract 3), or the first run looks for a column nothing ever wrote. A fixed width
    layout declares its own names, so those stay free to be tidier."""
    if not header:
        names = [f"field_{i + 1}" for i in range(width)]
        return names, names
    sources = [(first[i] if i < len(first) else "").strip() for i in range(width)]
    made = (_column_name(s, i) if reader else snake(s, f"col_{i + 1}") for i, s in enumerate(sources))
    return unique_names(made), sources


# -------------------------------------------------------------- delimiters


def _read(text: str, delimiter: str, limit: int | None = None) -> list[tuple[int, list[str]]]:
    """(line number, cells) for each non-blank record. csv.Error propagates."""
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    out = []
    for cells in reader:
        if cells and any(c.strip() for c in cells):
            out.append((reader.line_num, cells))
            if limit is not None and len(out) >= limit:
                break
    return out


def _sniff_delimiter(text: str) -> tuple[str, float] | None:
    best: tuple[float, int, int, str] | None = None
    for rank, d in enumerate(_DELIMITERS):
        widths = Counter(len(cells) for _, cells in _read(text, d, _SNIFF_LINES))
        if not widths:
            continue
        width, hits = max(widths.items(), key=lambda kv: (kv[1], kv[0]))
        share = hits / sum(widths.values())
        if width >= 2 and share >= _MIN_DELIMITER_SHARE:
            candidate = (share, width, -rank, d)
            if best is None or candidate > best:
                best = candidate
    return (best[3], best[0]) if best else None


NO_ROWS = ("The file has column names and no rows under them. Upload an export that holds rows. "
           "If that line is data, put a line of column names above it.")
NO_ROWS_THAT_FIT = ("The file has column names, and no line under them has the same number of fields. "
                    "Check the delimiter and the quotes in the export.")


def _profile_delimited(name: str, text: str, delimiter: str, cut: bool, loaded: bool = False) -> dict[str, Any] | None:
    rows = _read(text, delimiter)
    if not rows:
        return None
    width = Counter(len(c) for _, c in rows).most_common(1)[0][0]
    leader = 0
    while leader < min(_MAX_TRAILER, len(rows) - 1) and csv_header_record(rows[leader][1], width):
        leader += 1
    rows = rows[leader:]
    header, conf, reason = _is_header(rows[0][1], [c for _, c in rows[1:_SNIFF_LINES] if len(c) == width])
    first = rows[0][1]
    body = rows[1:] if header else rows
    trailer = named = 0
    says = None
    if not cut:
        while body and trailer < _MAX_TRAILER and csv_trailer_record(body[-1][1], width):
            named += bool(_TRAILER.match(body[-1][1][0]))
            says = says if says is not None else declared_rows([" ".join(body[-1][1])])
            body = body[:-1]
            trailer += 1
    cells = [c.strip() for c in first]
    while cells and not cells[-1]:
        cells.pop()
    names_only = not header and len(body) == 1 and len(cells) > 1 and _reads_as_names(cells)
    # "Total Wine,Rome" under the names is a store. "TOTAL,,42" is not.
    stores = any(len(c) == width and any(_HEADER_CELL.fullmatch(fold(x.strip())) for x in c[1:]) for _, c in rows[len(rows) - trailer:])
    if not loaded and not stores and (names_only or (header and not body)):
        return {"error": NO_ROWS if named == trailer else NO_ROWS_THAT_FIT}
    bad = [line for line, c in body if len(c) != width]
    good = [c for _, c in body if len(c) == width]
    truncated = cut or len(good) > MAX_ROWS
    good = good[:MAX_ROWS]
    names, sources = _column_names(first, header, width, reader=True)
    dropped = empty_trailing_columns(sources, [c for _, c in body]) if header else 0
    names, sources = names[:width - dropped], sources[:width - dropped]
    return {"format": "csv", "layout": {"delimiter": delimiter, "header": header}, "header_confidence": conf,
            **({"empty_trailing_columns": list(range(width - dropped + 1, width + 1))} if dropped else {}),
            "header_reason": reason, "rows": len(good), "truncated": truncated, "leader_rows": leader, "trailer_rows": trailer,
            "trailer_by_name": named, "declared_rows": says, "bad_rows": {"count": len(bad), "lines": bad[:_MAX_BAD_LINES]},
            "_cells": good, "_names": names, "_sources": sources,
            "_left_out": [c for _, c in body if len(c) != width]}


# ------------------------------------------------------------- fixed width


def _position_stats(lines: list[str], length: int) -> list[dict[str, Any]]:
    stats = []
    for i in range(length):
        chars = {ln[i] for ln in lines}
        stats.append({"chars": chars, "blank": chars == {" "}, "digit": all(c.isdigit() for c in chars),
                      "no_digit": not any(c.isdigit() for c in chars), "letter": any(c.isalpha() for c in chars)})
    return stats


def _boundaries(lines: list[str], length: int) -> list[dict[str, Any]]:
    """Field starts from column alignment. Three signals, weakest last:
    a gutter blank in every row; a change between all digits and no digits;
    a varied digit followed by a run of constant zeros, which is a zero padded
    field abutting the one before it."""
    st = _position_stats(lines[:_BOUNDARY_SAMPLE], length)
    starts = [{"start": 0, "boundary": "record_start", "confidence": 1.0}]
    for i in range(1, length):
        prev, cur = st[i - 1], st[i]
        if cur["blank"]:
            continue
        if prev["blank"]:
            if all(p["blank"] for p in st[:i]):
                continue  # padding in front of a right justified first field
            lone = not st[i - 2]["blank"] and st[i - 2]["letter"] and cur["letter"]
            if not st[i - 2]["blank"] and _constant_prefix(st, i - 1, starts[-1]["start"]):
                continue  # one blank after text that never changes: "Brightline #101"
            starts.append({"start": i, "boundary": "gutter", "confidence": 0.6 if lone else 0.9})
        elif (
            (prev["digit"] and cur["no_digit"] and cur["letter"])
            or (prev["no_digit"] and prev["letter"] and cur["digit"]
                and not _constant_prefix(st, i, starts[-1]["start"]))
        ):
            starts.append({"start": i, "boundary": "class_change", "confidence": 0.8})
        elif prev["digit"] and len(prev["chars"]) > 1 and _zero_run(st, i) >= _ZERO_PAD_RUN:
            starts.append({"start": i, "boundary": "zero_pad", "confidence": 0.5})
    for here, after in zip(starts, [*starts[1:], {"start": length}]):
        here["width"] = after["start"] - here["start"]
    return starts


def _constant_prefix(st: list[dict[str, Any]], i: int, field_start: int) -> bool:
    """SKU00123: letters that never change are part of the code, not a field."""
    return all(len(st[p]["chars"]) == 1 for p in range(field_start, i))


def _zero_run(st: list[dict[str, Any]], i: int) -> int:
    run = 0
    while i + run < len(st) and st[i + run]["chars"] == {"0"}:
        run += 1
    return run


def _sniff_fixed(lines: list[str]) -> int | None:
    """The record length, when most lines share one and they are long enough to split."""
    if len(lines) < 2:
        return None
    length, hits = Counter(len(ln) for ln in lines).most_common(1)[0]
    if length < 2 or hits / len(lines) < _MIN_FIXED_SHARE or hits < 2:
        return None
    records = [ln for ln in lines if len(ln) == length]
    return length if len(_boundaries(records, length)) >= 2 else None


def record_length(lines: list[str]) -> int | None:
    """The length most records share, or None. A title or a closing note may have its own."""
    if not lines:
        return None
    length, hits = Counter(map(len, lines)).most_common(1)[0]
    start, end = 0, len(lines)
    while start < min(_MAX_TRAILER, end) and len(lines[start]) != length:
        start += 1
    while end > max(start, len(lines) - _MAX_TRAILER) and len(lines[end - 1]) != length:
        end -= 1
    return length if hits >= 2 and hits / (end - start) >= _MIN_FIXED_SHARE else None


def _profile_fixed(name: str, lines: list[str], length: int | None, cut: bool,
                   given: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """`given`: the fields a person set, or a workspace reads this file by. Then I guess none,
    and the lines need no shared `length`: a short line ends in blanks, as the reader has it."""
    def odd(line: str) -> bool:
        return length is not None and len(line) != length

    leader = 0
    while leader < len(lines) and fixed_header_record(lines[leader], length or len(lines[leader])):
        if leader >= _MAX_TRAILER:
            break
        leader += 1
    body = list(enumerate(lines, 1))[leader:]
    trailer = named = 0
    declared = None
    if not cut:
        while body and trailer < _MAX_TRAILER and fixed_trailer_record(body[-1][1], length or len(body[-1][1])):
            named += bool(_RECORD_TRAILER.match(body[-1][1]))
            declared = declared if declared is not None else declared_rows([body[-1][1]])
            body = body[:-1]
            trailer += 1
    bad = [n for n, ln in body if odd(ln)]
    records = [ln for _, ln in body if not odd(ln)]

    header, conf, reason = False, 0.7, "Mainframe records usually carry no names, so fields are numbered."
    def cut_into(rows: list[str]) -> list[dict[str, Any]]:
        if given is None:
            return _boundaries(rows, length)
        return [{"name": f["name"], "start": f["start"], "width": f["width"], "boundary": "given", "confidence": 1.0}
                for f in given]

    fields = cut_into(records)
    if len(records) > 2:
        below = cut_into(records[1:])
        first = [records[0][f["start"]:f["start"] + f["width"]] for f in below]
        rest = [[ln[f["start"]:f["start"] + f["width"]] for f in below] for ln in records[1:_SNIFF_LINES]]
        is_header, h_conf, h_reason = _is_header(first, rest)
        if is_header and len(below) >= 2:
            header, conf, reason, fields = True, h_conf, h_reason, below
    head_cells = [records[0][f["start"]:f["start"] + f["width"]] for f in fields] if records else []
    data = records[1:] if header else records
    truncated = cut or len(data) > MAX_ROWS
    data = data[:MAX_ROWS]
    names, sources = _column_names(head_cells, header, len(fields))
    if given is not None:
        names = sources = [f["name"] for f in fields]
    for f, n in zip(fields, names):
        f["name"] = n
    cells = [[ln[f["start"]:f["start"] + f["width"]] for f in fields] for ln in data]
    return {"format": "fixed_width", "layout": {"fields": fields, "header": header}, "header_confidence": conf,
            "header_reason": reason, "rows": len(data), "truncated": truncated, "leader_rows": leader,
            "trailer_rows": trailer, "trailer_by_name": named, "declared_rows": declared,
            "bad_rows": {"count": len(bad), "lines": bad[:_MAX_BAD_LINES]},
            "_cells": cells, "_names": names, "_sources": sources,
            "_left_out": [[ln[f["start"]:f["start"] + f["width"]] for f in fields] for _, ln in body if odd(ln)]}


# ------------------------------------------------------------------- files


def _candidate_keys(columns: list[dict[str, Any]], rows: int, truncated: bool) -> list[dict[str, Any]]:
    found = []
    for c in columns:
        if rows < 2 or c["nulls"] or c["distinct"] != rows or c["type"] not in ("int", "string"):
            continue
        named = bool(_KEY_NAME.search(c["name"]))
        conf = 0.9 if named else 0.6
        reason = "Unique and never null in every row read."
        if named:
            reason += " The name also reads like a key."
        if truncated:
            conf = 0.5 if named else 0.4
            reason += " The file was cut at a cap, so the rows I did not read could break it."
        found.append({"column": c["name"], "confidence": conf, "reason": reason})
    return sorted(found, key=lambda k: -k["confidence"])


def _profile_file(name: str, raw: bytes, loaded: bool = False,
                  given: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], dict[str, tuple[int, set[str]]]]:
    cut = len(raw) > MAX_BYTES
    text, encoding, enc_conf, enc_reason = _decode(raw[:MAX_BYTES], cut)
    if cut:  # the last line is whole only by luck
        text = text[:text.rfind("\n") + 1]
    # Not str.splitlines: that also breaks on form feeds and other characters
    # a mainframe record can legally hold.
    lines = [ln for ln in _LINE_END.split(text) if ln.strip()]
    sniffed = None if given else _sniff_delimiter(text)
    if given:
        # With no usual length the blanks were trimmed at the end of each line, and the run reads those lines.
        out = _profile_fixed(name, lines, record_length(lines), cut, given) if lines else None
        fmt_conf = 1.0
        fmt_reason = "Its fields were set by hand or by the workspace, so I did not guess them."
    elif sniffed:
        d, share = sniffed
        out = _profile_delimited(name, text, d, cut, loaded)
        fmt_conf = round(min(0.95, share), 4)
        fmt_reason = "One delimiter gives the same field count on most rows."
    else:
        length = _sniff_fixed(lines)
        if length:
            out = _profile_fixed(name, lines, length, cut)
            fmt_conf = 0.8
            fmt_reason = "No delimiter fits, most lines share one length, and the columns line up."
        else:
            out = _profile_delimited(name, text, ",", cut, loaded)
            fmt_conf = 0.3
            fmt_reason = "No delimiter fits and the lines do not align, so I read one text column. Check this file."
    if out is None:
        return {"name": name, "error": "The file holds no rows."}, {}
    if "error" in out:
        return {"name": name, "error": out["error"]}, {}
    cells, names, sources = out.pop("_cells"), out.pop("_names"), out.pop("_sources")
    left_out = out.pop("_left_out")  # records of another shape: not profiled, and the run still loads them
    columns, values = [], {}
    better = _readable_names(names, sources)
    for i, (n, s) in enumerate(zip(names, sources)):
        col, vals = _profile_column(n, s, [r[i] for r in cells])
        if better[i]:
            col["readable"] = better[i]
        columns.append(col)
        values[n] = vals
    out["layout"]["encoding"] = encoding
    return ({"name": name, "source": snake(fold(name.rsplit(".", 1)[0]), "source"), "format_confidence": fmt_conf, "format_reason": fmt_reason, "encoding_confidence": enc_conf,
             "encoding_reason": enc_reason, **out, "columns": columns,
             "candidate_keys": [k for k in _candidate_keys(columns, out["rows"], out["truncated"])
                                if not left_out or _holds(k["column"], names, cells, left_out)]}, values)


def _holds(column: str, names: list[str], cells: list[list[str]], left_out: list[list[str]]) -> bool:
    """Is this key still one with the rows the profile left out? Silver keeps one row per key."""
    i = names.index(column)
    seen = [r[i].strip() if i < len(r) else "" for r in cells + left_out]  # a short record is not padded: it can be wide
    return "" not in seen and len(set(seen)) == len(seen)


# ------------------------------------------------------------------- joins


def _join_stem(column: str, file_name: str) -> str:
    if column == "id":
        stem = snake(file_name.rsplit(".", 1)[0], "")
        return re.sub(r"ies$", "y", stem) if stem.endswith("ies") else stem.removesuffix("s")
    return _KEY_SUFFIX.sub("", column)


def _name_score(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if _GENERATED_NAME.fullmatch(a) or _GENERATED_NAME.fullmatch(b):
        return 0.0  # I made these names up, so they are no evidence of anything
    if _TRAILING_NUMBER.sub("", a) == _TRAILING_NUMBER.sub("", b):
        return 0.0  # addr_1 and addr_2 are siblings, not the same thing
    short, long = sorted((a, b), key=len)
    if len(short) >= 3 and long.startswith(short):
        return 0.85
    return round(difflib.SequenceMatcher(None, a, b).ratio(), 4)


def _candidate_joins(files: list[dict[str, Any]], values: dict[str, dict[str, tuple[int, set[str]]]]) -> list[dict[str, Any]]:
    joins = []
    usable = [f for f in files if "error" not in f]
    for i, left in enumerate(usable):
        for right in usable[i + 1:]:
            for a in left["columns"]:
                for b in right["columns"]:
                    join = _join(left, a, values[left["name"]][a["name"]], right, b, values[right["name"]][b["name"]])
                    if join:
                        joins.append(join)
    return sorted(joins, key=lambda j: (-j["confidence"], j["left"], j["right"]))


def _join(lf: dict[str, Any], a: dict[str, Any], a_vals: tuple[int, set[str]],
          rf: dict[str, Any], b: dict[str, Any], b_vals: tuple[int, set[str]]) -> dict[str, Any] | None:
    if a["type"] not in ("int", "string") or b["type"] not in ("int", "string"):
        return None
    a_key = a["distinct"] == lf["rows"] and not a["nulls"]
    b_key = b["distinct"] == rf["rows"] and not b["nulls"]
    if not (a_key or b_key):
        return None  # a shared low cardinality attribute, not a relationship
    score = _name_score(_join_stem(a["name"], lf["name"]), _join_stem(b["name"], rf["name"]))
    if score < _MIN_NAME_SCORE:
        return None
    k = max(a_vals[0], b_vals[0])
    a_set = {v for v in a_vals[1] if _bucket(v) % (1 << k) == 0}
    b_set = {v for v in b_vals[1] if _bucket(v) % (1 << k) == 0}
    if not a_set or not b_set:
        return None
    shared = len(a_set & b_set)
    overlap = round(shared / min(len(a_set), len(b_set)), 4)
    if overlap < _MIN_JOIN_OVERLAP:
        return None
    left, right = f"{lf['name']}.{a['name']}", f"{rf['name']}.{b['name']}"
    parent, child = (a_set, b_set) if a_key else (b_set, a_set)
    orphans = len(child - parent)
    return {"left": left, "right": right, "unique_side": left if a_key else right, "name_score": score,
            "overlap": overlap, "orphans": orphans, "sampled": k > 0, "confidence": round(min(score, overlap), 4),
            "reason": (f"The names are similar and {shared} distinct values match after dropping leading zeros. "
                       f"Values on the many side with no match: {orphans}."
                       + (" Those counts come from a fixed hash sample of the values." if k else ""))}


# ------------------------------------------------------------------ entry points


def profile_files(files: Iterable[tuple[str, bytes | Callable[[], bytes]]],
                  loaded: bool = False, layouts: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """The pure core: names and bytes in, a profile out. No ids, paths or clocks,
    so a golden can pin it. Bytes may be a callable, so skipped files are never read.
    `loaded`: a workspace reads these files already, so one line of text is a row of data.
    `layouts`: {file: fields} for the fixed width files whose fields are known."""
    out: list[dict[str, Any]] = []
    values: dict[str, dict[str, tuple[int, set[str]]]] = {}
    skipped: list[str] = []
    for i, (name, raw) in enumerate(files):
        if i >= MAX_FILES:
            skipped.append(name)
            continue
        data = raw() if callable(raw) else raw
        try:
            f, vals = _profile_file(name, data, loaded, (layouts or {}).get(name))
        except csv.Error:
            f, vals = {"name": name, "error": "A field is over the CSV parser limit, or quoting never closes."}, {}
        except UnicodeDecodeError:
            f, vals = {"name": name, "error": "The bytes do not decode under the encoding the file declares."}, {}
        out.append(f)
        values[name] = vals
    return {"files": out, "candidate_joins": _candidate_joins(out, values), "skipped": skipped}


def profile(org_id: str, upload_id: str, log: Callable[[str], Any],
            layouts: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """The job handler. Writes profile.json, proposal.json and workspace.yaml beside
    the upload. The raw files stay read only, and upload names cannot collide with
    these, because .json and .yaml are not allowed extensions."""
    d = uploads.upload_dir(org_id, upload_id)
    manifest = uploads.manifest(org_id, upload_id)

    def reader(name: str) -> Callable[[], bytes]:
        def read() -> bytes:
            with open(safe_child(d, name, pattern=FILE_NAME), "rb") as fh:
                return fh.read(MAX_BYTES + 1)
        return read

    names = [f["name"] for f in manifest["files"]]
    log(f"profiling {len(names)} files")
    result = profile_files(((n, reader(n)) for n in names), layouts=layouts)
    proposal = propose(result, upload_id)
    proposal["layouts"] = layouts or {}  # a second edit has to carry the first one along
    from .layouts import cuttable
    # A .csv I could split is what it says it is. A .dat or a .txt can hold a comma by chance.
    proposal["by_position"] = [f["name"] for f in result["files"] if "error" not in f
                               and (f["format"] == "fixed_width" or len(f["columns"]) == 1 or not f["name"].lower().endswith((".csv", ".tsv")))
                               and cuttable(org_id, upload_id, f["name"])]
    # Here and not at the top of the file: the drafter reads this module's rules.
    from .silver_draft import draft, read_from_folder
    proposal["silver"] = draft(result, proposal["workspace"], read_from_folder(d))
    write_private(d / "profile.json", json.dumps({"upload_id": upload_id, **result}, indent=1, sort_keys=True))
    write_private(d / "proposal.json", json.dumps(proposal, indent=1, sort_keys=True))
    write_private(d / "workspace.yaml", yaml.safe_dump(proposal["workspace"], sort_keys=False))
    log(f"proposed {len(proposal['workspace']['sources'])} sources with {len(proposal['decisions'])} decisions")
    log(f"drafted silver for {sum('error' not in s for s in proposal['silver']['sources'])} sources")
    return {"files": len(result["files"]), "sources": len(proposal["workspace"]["sources"])}
