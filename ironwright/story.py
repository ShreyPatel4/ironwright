"""`ironwright demo`: one company, run for real, told in a screen a stranger can read.

Everything printed here comes from the reports the run just wrote. Nothing is typed in.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import textwrap
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .packs import Pack

WIDTH = 86
EVIDENCE = re.compile(r"\s*\[ev:([^\]#]+)[^\]]*\]")


def _report(pack: Pack, name: str) -> Any:
    return json.loads((pack.paths.reports / f"{name}.json").read_text())


def _runs(pack: Pack) -> list[dict[str, Any]]:
    return [r for uc in _report(pack, "agents").values() for r in uc["runs"]]


def _tries(run: dict[str, Any], status: str) -> list[dict[str, Any]]:
    return [a for a in (run.get("proposal") or {}).get("attempts") or [] if a["status"] == status]


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count:,} {one if count == 1 else many or one + 's'}"


# ---------------- one line per stage ----------------
def _generate(pack: Pack) -> str:
    planted = len(json.loads(pack.paths.ground_truth.read_text()).get("planted", []))
    feeds = len(pack.spec["sources"]) + len(pack.spec.get("legacy_reports", []))
    return f"{_n(feeds, 'old system or export', 'old systems and exports')}, with {_n(planted, 'problem')} planted in them"


def _migrate(pack: Pack) -> str:
    writes = _report(pack, "migrate")["writes"]
    raw = sum(w["rows"] for w in writes if w["table"].startswith("bronze."))
    flagged = sum(not c["passed"] for w in writes for c in w["checks"])
    return (f"{_n(raw, 'raw row')} into {_n(len(writes), 'Iceberg table')}, "
            f"{_n(flagged, 'quality check')} flagged, {_n(sum(not w['published'] for w in writes), 'table')} held back")


def _reconcile(pack: Pack) -> str:
    counts = [r["counts"] for r in _report(pack, "reconcile")["rules"]]
    total = {k: sum(c[k] for c in counts) for k in counts[0]}
    return (f"against the old reports: {total['match'] + total['within_tolerance']} match, "
            f"{total['explained']} differ for a known reason, {total['unexplained']} unexplained")


def _ontology(pack: Pack) -> str:
    types = _report(pack, "ontology")["object_types"].values()
    return (f"{_n(sum(t['candidates'] for t in types), 'source record')} became "
            f"{_n(sum(t['objects'] for t in types), 'business object')}")


def _agents(pack: Pack) -> str:
    runs = _runs(pack)
    return (f"{_n(len(runs), 'case')}. Policy refused the first choice in {sum(bool(_tries(r, 'denied')) for r in runs)}, "
            f"{sum(bool(r.get('review')) for r in runs)} waited for a person")


def _evals(pack: Pack) -> str:
    layers = _report(pack, "evals")["layers"]
    failed = [x["layer"] for x in layers if not x["passed"]]
    return (f"{len(layers) - len(failed)} of {len(layers)} layers pass against the planted answers"
            + (f". FAILED: {', '.join(failed)}" if failed else ""))


# stage: (what I call it on screen, the line)
STEPS = {"generate": ("made", _generate), "migrate": ("loaded", _migrate), "reconcile": ("compared", _reconcile),
         "ontology": ("joined", _ontology), "agents": ("decided", _agents), "evals": ("checked", _evals)}


def heading(pack: Pack) -> str:
    return textwrap.fill(f"{pack.title}. {pack.spec.get('tagline', '')}".strip(), WIDTH)


def step_line(pack: Pack, stage: str, seconds: float) -> str:
    label, line = STEPS[stage]
    return f"  {label:<9} {line(pack)}  ({seconds:.1f}s)"


# ---------------- one case, start to finish ----------------
def pick_case(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The run that shows the most: policy refused something, a person decided, and it was
    written back. A tie goes to the one that cites the most evidence, then to the first."""
    return max(runs, default=None, key=lambda r: (bool(_tries(r, "denied")) + bool(r.get("review")),
                                                  bool(r.get("review")), len(r.get("cited") or [])))


def _row(label: str, text: str) -> str:
    return textwrap.fill(text, WIDTH, initial_indent=f"  {label:<9} ", subsequent_indent=" " * 12, break_on_hyphens=False)


def _words(name: str) -> str:
    return name.replace("_", " ")


def case_lines(run: dict[str, Any]) -> list[str]:
    seen = " ".join((run.get("narrative") or "").split())
    out = [f"One case: {', '.join(map(str, run['objects'].values()))}", _row("found", EVIDENCE.sub("", seen))]
    sources = list(dict.fromkeys(_words(e) for e in EVIDENCE.findall(seen)))
    if sources:
        out.append(_row("evidence", ", ".join(sources)))
    out += [_row("refused", f"\"{_words(a['action'])}\", by policy: {a['reason']}") for a in _tries(run, "denied")]
    out += [_row("asked", f"\"{_words(a['action'])}\" needs a person first") for a in _tries(run, "needs_approval")]
    review = run.get("review")
    if review:
        said = "approved" if review["approved"] else "rejected"
        out.append(_row(said, f"by {review['by']}, who is simulated here"))
    end = run.get("outcome") or {}
    if end.get("status") in ("applied", "applied_pending_sync"):
        made = f", which made {end['created']['type']} {end['created']['id']}" if end.get("created") else ""
        told = {"delivered": ". The old system, a stand-in here, took the write",
                "pending": ". The write to the old system waits in the queue"}.get(end.get("writeback"), "")
        if end.get("writeback") == "failed":
            out.append(_row("undone", f"\"{_words(end['action'])}\"{made}. The old system refused the write, so it was taken back"))
        else:
            out.append(_row("done", f"\"{_words(end['action'])}\"{made}{told}"))
    return out


# ---------------- what to type next ----------------
def _installed_from() -> str | None:
    """Where this copy came from, in the form uv takes. None means a package index."""
    try:
        origin = json.loads(distribution("ironwright").read_text("direct_url.json") or "null")
    except PackageNotFoundError:
        return None
    if not origin:
        return None
    at = urlsplit(origin["url"])  # a token in the address stays off the screen: no password, no query
    user, _, host = at.netloc.rpartition("@")
    keep = user.split(":")[0] + "@" if user and at.scheme == "ssh" else ""
    url = f"{at.scheme}://{keep}{host}{at.path}"
    vcs = origin.get("vcs_info")
    if not vcs:
        return url
    asked = vcs.get("requested_revision")
    return f"{vcs['vcs']}+{url}" + (f"@{asked}" if asked else "")


def typed_as() -> tuple[str, str | None]:
    """(what to type for `ironwright` in this shell, how to install it for good if it is not).

    uvx and `uv run` put the command on PATH for one run only. After it the shell does not
    know `ironwright`, so a bare `ironwright list` ends in "command not found"."""
    if "UV" not in os.environ:  # uv sets this for whatever it starts
        ran = Path(sys.argv[0])
        if ran.name == "ironwright" and ran.is_file() and not shutil.which("ironwright"):
            return shlex.quote(str(ran)), None  # typed as a path, in a venv that is not active
        return "ironwright", None
    ours, active = Path(sys.prefix).resolve(), os.environ.get("VIRTUAL_ENV")
    if active and Path(active).resolve() == ours:
        project = ours.parent
        if "UV_RUN_RECURSION_DEPTH" not in os.environ:
            return "ironwright", None
        if (project / "pyproject.toml").is_file():
            here = Path.cwd().resolve()
            where = "" if project in (here, *here.parents) else f"--project {shlex.quote(str(project))} "
            return f"uv run {where}ironwright", None
    origin = shlex.quote(_installed_from() or "ironwright")
    return f"uvx --from {origin} ironwright", f"uv tool install {origin}"


def closing(pack: Pack) -> list[str]:
    run = pick_case(_runs(pack))
    other = "retail" if pack.name != "retail" else "banking_aml"
    typed, keep = typed_as()
    steps = [("list", "all the companies"), (f"demo --pack {other}", "another one")]
    if run:
        steps.insert(0, (f"trace --pack {pack.name} --id {run['trace_id']}", "this case, step by step"))
    wide = max(len(command) for command, _ in steps)
    if keep:  # too long for one line each, and a wrapped command does not paste
        after = [line for command, what in steps for line in (f"  {what}", f"    {typed} {command}")]
        after += ["  to type only \"ironwright\" from now on", f"    {keep}"]
    else:
        after = [f"  {typed} {command:<{wide}}  {what}" for command, what in steps]
    return ["", *(case_lines(run) if run else ["No cases came up in this run."]), "", "Next", *after, "",
            "The company is made up, and no model was called: rules decide." if _offline(pack)
            else "The company is made up. Rules decide, and the model only wrote the explanation.",
            f"The files are in {pack.paths.root}. Delete that folder to clean up."]


def _offline(pack: Pack) -> bool:
    return all(uc["llm"].startswith("offline") for uc in _report(pack, "agents").values())
