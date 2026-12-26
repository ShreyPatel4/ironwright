"""The promotion gate. The model writes code. It never decides that its code ships.

```mermaid
stateDiagram-v2
  [*] --> Drafted: agent writes spec, code, tests
  Drafted --> Staged: runs in a sandbox on a sample
  Staged --> Evaluated: evaluator and compliance score it
  Evaluated --> Drafted: below threshold, agent retries (max 3)
  Evaluated --> Escalated: supervisor packages evidence
  Escalated --> Approved: human approves in the inbox
  Escalated --> Drafted: human rejects with a reason
  Approved --> Promoted: supervisor watches the deploy
  Approved --> Drafted: it never went live, and a human takes the approval back
  Promoted --> Observed: monitors on
  Observed --> Drafted: drift or a broken contract reopens it
```

Every transition is checked against the arrows above, written as one span and one row
in a hash-chained audit log, and persisted in the run record. The gate is generic over a
staged pipeline change: a layer, its model files, their contract, tests and DQ rules.

Staging runs in an in-memory DuckDB with its own catalog, `sandbox_<run>`, on a sample of
bronze. It never opens a live store or a models folder. promote() is the only road to a
live models folder, and it walks the fixed act() order: idempotency, policy, params,
preconditions, approval, edits, outbox, audit. Policy runs before validation and denies
by default. The approval is checked again here, so a decision written around decide()
does not count.
"""
from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from .. import auth
from ..config import private_dir
from ..policy import PolicyEngine
from ..sqlguard import SqlRejected, apply_limits, guard_select
from ..tenancy.models import ROLES, at_least
from ..tracing import Tracer

MAX_ATTEMPTS = 3
APPROVER_ROLE = "admin"
LAYERS = ("silver", "gold")
SAMPLE_ROWS = 200
UNKNOWN = "unknown"  # in chosen_by: something changed and no name is on it
PROMOTE_STEPS = ("idempotency", "policy", "params", "preconditions", "approval", "edits", "outbox", "audit")

_MODEL_FILE = re.compile(r"[a-z0-9][a-z0-9_]{0,62}\.sql")
_IDENT = re.compile(r"[a-z][a-z0-9_]{0,62}")
_RUN_ID = re.compile(r"run-[0-9a-f]{10}")
_CARD_ID = re.compile(r"card-[0-9a-f]{12}")


class GateError(Exception):
    """A refusal. The message is ours and names no cell value, so it is safe to show."""


class State(str, Enum):
    DRAFTED = "drafted"
    STAGED = "staged"
    EVALUATED = "evaluated"
    ESCALATED = "escalated"
    APPROVED = "approved"
    PROMOTED = "promoted"
    OBSERVED = "observed"


TRANSITIONS: dict[State | None, frozenset[State]] = {
    None: frozenset({State.DRAFTED}),
    State.DRAFTED: frozenset({State.STAGED}),
    State.STAGED: frozenset({State.EVALUATED}),
    State.EVALUATED: frozenset({State.DRAFTED, State.ESCALATED}),
    State.ESCALATED: frozenset({State.APPROVED, State.DRAFTED}),
    State.APPROVED: frozenset({State.PROMOTED, State.DRAFTED}),
    State.PROMOTED: frozenset({State.OBSERVED}),
    State.OBSERVED: frozenset({State.DRAFTED}),
}


def allowed(frm: State | str | None, to: State | str) -> bool:
    frm = State(frm) if frm is not None else None
    return State(to) in TRANSITIONS[frm]


def _j(v: Any) -> str:
    return json.dumps(v, sort_keys=True, default=str)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def model_table(file_name: str) -> str:
    """01_claims.sql -> claims, the same rule the workspace models use."""
    stem = file_name[: -len(".sql")]
    return stem.split("_", 1)[1] if stem[:2].isdigit() and "_" in stem else stem


# ---------------------------------------------------------------- the change

@dataclass
class Change:
    """One staged pipeline change. Any drafter can produce it: the silver builder from the
    silver draft today, the bridge planner later."""
    layer: str
    models: dict[str, str]
    contract: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tests: list[dict[str, str]] = field(default_factory=list)
    dq: list[dict[str, str]] = field(default_factory=list)
    masking: dict[str, dict[str, str]] = field(default_factory=dict)
    purpose: str = ""
    agent: str = ""
    requested_by: str = ""
    note: str = ""
    # Who changed the choices behind this draft after the requester asked for it.
    chosen_by: list[str] = field(default_factory=list)
    # {source: how its file becomes columns} for each source these models read. See legacy.reading.
    reads: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Change:
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})

    def content_hash(self) -> str:
        """What an approval signs. The note is narration, so it is left out.
        So are an empty chosen_by and reads, or a card from before those fields would no longer match."""
        body = {k: v for k, v in self.to_dict().items() if k != "note" and (k not in ("chosen_by", "reads") or v)}
        return hashlib.sha256(_j(body).encode()).hexdigest()

    def tables(self) -> list[str]:
        return [model_table(f) for f in sorted(self.models)]

    def validate(self) -> None:
        if self.layer not in LAYERS:
            raise GateError(f"a change lands in {' or '.join(LAYERS)}, not {self.layer!r}")
        if not self.models:
            raise GateError("a change carries at least one model")
        for name, sql in self.models.items():
            if not isinstance(name, str) or not _MODEL_FILE.fullmatch(name):
                raise GateError(f"bad model file name {name!r}")
            if not _IDENT.fullmatch(model_table(name)):
                raise GateError(f"bad model table name in {name!r}")
            try:
                guard_select(sql)
            except SqlRejected as e:
                raise GateError(f"model {name}: {e}") from e
        for t in self.tests:
            try:
                guard_select(t["sql"])
            except (SqlRejected, KeyError, TypeError) as e:
                raise GateError(f"test {t.get('name')!r}: must be one select") from e
        if not auth.is_agent(self.agent):
            raise GateError("a change is drafted by an agent principal")
        if not self.requested_by or auth.is_agent(self.requested_by):
            raise GateError("a change is requested by a human principal")


# ---------------------------------------------------------------- the store

# One writer at a time per bridge folder. A thread lock per folder inside this process, and
# an flock on a file in the folder across processes. Reentrant per thread, because decide()
# holds it across the transition and the audit row it writes.
_FOLDER_LOCKS: dict[str, threading.RLock] = {}
_FOLDER_LOCKS_GUARD = threading.Lock()
_HELD = threading.local()


@contextmanager
def _folder_lock(root: Path) -> Iterator[None]:
    key = str(root)
    with _FOLDER_LOCKS_GUARD:
        rlock = _FOLDER_LOCKS.setdefault(key, threading.RLock())
    with rlock:
        held: dict[str, tuple[int, int]] = getattr(_HELD, "held", None) or {}
        _HELD.held = held
        depth, fd = held.get(key, (0, -1))
        if depth == 0:
            fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        held[key] = (depth + 1, fd)
        try:
            yield
        finally:
            depth, fd = held[key]
            if depth == 1:
                del held[key]
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            else:
                held[key] = (depth - 1, fd)


class BridgeStore:
    """One folder per workspace. Runs are JSON, cards and the outbox are append-only JSONL,
    and the audit log is hash-chained JSONL, so a tenant workspace with no ontology store
    still has a tamper-evident record."""

    def __init__(self, root: Path):
        self.root = private_dir(Path(root))
        private_dir(self.root / "runs")
        self.tracer = Tracer(self.root / "traces")

    def locked(self):
        return _folder_lock(self.root)

    # audit
    def audit(self, **rec: Any) -> dict[str, Any]:
        # seq is read then written: two writers taking the same seq would break the chain
        # for an honest reason the verifier cannot tell from tampering.
        with self.locked():
            path = self.root / "audit.jsonl"
            rows = self.audit_rows()
            prev = rows[-1]["hash"] if rows else "genesis"
            row = {**rec, "seq": len(rows) + 1, "ts": round(time.time(), 6), "prev_hash": prev}
            row["hash"] = hashlib.sha256((prev + _j(row)).encode()).hexdigest()
            self._append(path.name, row)
            return row

    def audit_rows(self) -> list[dict[str, Any]]:
        return self._lines("audit.jsonl")

    def verify_audit_chain(self) -> bool:
        prev = "genesis"
        for row in self.audit_rows():
            body = {k: v for k, v in row.items() if k != "hash"}
            if row.get("prev_hash") != prev or hashlib.sha256((prev + _j(body)).encode()).hexdigest() != row.get("hash"):
                return False
            prev = row["hash"]
        return True

    def audit_report(self) -> tuple[list[dict[str, Any]], bool]:
        """The rows and whether the chain holds, for a reader. Damage is an answer here and never
        an error: the rows before it still show. Runs with no log at all are damage too."""
        path, rows = self.root / "audit.jsonl", []
        data = path.read_bytes() if path.exists() else b""
        for line in data[: data.rfind(b"\n") + 1].split(b"\n"):
            if line.strip():
                try:
                    row = json.loads(line)
                    row["hash"], row["prev_hash"]
                except (ValueError, TypeError, KeyError):
                    return rows, False
                rows.append(row)
        if not rows:
            return rows, not any((self.root / "runs").glob("run-*.json"))
        return rows, self.verify_audit_chain()

    # runs
    def _run_path(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise GateError("no such run")
        return self.root / "runs" / f"{run_id}.json"

    def run(self, run_id: str) -> dict[str, Any]:
        try:
            return json.loads(self._run_path(run_id).read_text())
        except FileNotFoundError as e:
            raise GateError("no such run") from e

    def put_run(self, run: dict[str, Any]) -> None:
        path = self._run_path(run["run_id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(_j(run))
        tmp.replace(path)

    def runs(self) -> list[dict[str, Any]]:
        out = [json.loads(p.read_text()) for p in (self.root / "runs").glob("run-*.json")]
        return sorted(out, key=lambda r: r.get("created", 0))

    # cards
    def append_card(self, rec: dict[str, Any]) -> None:
        self._append("cards.jsonl", rec)

    def card(self, card_id: str) -> dict[str, Any]:
        if not isinstance(card_id, str) or not _CARD_ID.fullmatch(card_id):
            raise GateError("no such card")
        found = [c for c in self._lines("cards.jsonl") if c.get("card_id") == card_id]
        if not found:
            raise GateError("no such card")
        return found[-1]

    def cards(self) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for c in self._lines("cards.jsonl"):
            latest[c["card_id"]] = c
        return sorted(latest.values(), key=lambda c: c.get("created", 0))

    # outbox and idempotency
    def append_outbox(self, rec: dict[str, Any]) -> None:
        self._append("outbox.jsonl", rec)

    def outbox(self) -> list[dict[str, Any]]:
        return self._lines("outbox.jsonl")

    def idempotent(self, key: str) -> dict[str, Any] | None:
        return next((r["result"] for r in self._lines("idempotency.jsonl") if r["key"] == key), None)

    def remember(self, key: str, result: dict[str, Any]) -> None:
        self._append("idempotency.jsonl", {"key": key, "result": result})

    # A line counts once its newline is written. A process killed halfway leaves a torn tail:
    # readers skip it, and the next writer cuts it off before it adds its own line.
    def _append(self, name: str, rec: dict[str, Any]) -> None:
        with self.locked(), open(self.root / name, "ab+") as f:
            f.seek(0)
            whole = f.read().rfind(b"\n") + 1
            f.truncate(whole)
            f.write((_j(rec) + "\n").encode())

    def _lines(self, name: str) -> list[dict[str, Any]]:
        path = self.root / name
        if not path.exists():
            return []
        data = path.read_bytes()
        return [json.loads(line) for line in data[: data.rfind(b"\n") + 1].split(b"\n") if line.strip()]


# ---------------------------------------------------------------- transitions

def transition(store: BridgeStore, run_id: str, to: State, actor: str, **detail: Any) -> dict[str, Any]:
    with store.locked():
        return _transition(store, run_id=run_id, to=to, actor=actor, **detail)


def _transition(store: BridgeStore, run_id: str, to: State, actor: str, **detail: Any) -> dict[str, Any]:
    run = store.run(run_id)
    frm = run.get("state")
    if not allowed(frm, to):
        raise GateError(f"a run cannot go from {frm or 'nothing'} to {State(to).value}")
    with store.tracer.span("bridge.transition", run_id=run_id, frm=frm, to=State(to).value, actor=actor) as sp:
        run["state"] = State(to).value
        run["history"].append({"from": frm, "to": State(to).value, "actor": actor, "ts": time.time(),
                               **{k: v for k, v in detail.items() if k in ("reason", "card_id", "attempt")}})
        store.put_run(run)
        row = store.audit(kind="transition", run_id=run_id, actor=actor, status=State(to).value,
                          to=State(to).value, **{"from": frm}, **detail)
        sp.set(audit_seq=row["seq"])
    return run


def new_run_id() -> str:
    return f"run-{uuid.uuid4().hex[:10]}"


def open_run(store: BridgeStore, change: Change, sample_rows: int = SAMPLE_ROWS,
             source: dict[str, Any] | None = None, run_id: str | None = None) -> dict[str, Any]:
    change.validate()
    run_id = run_id or new_run_id()
    store.put_run({"run_id": run_id, "layer": change.layer, "agent": change.agent,
                   "requested_by": change.requested_by, "tables": change.tables(), "state": None,
                   "attempt": 1, "cycle": 1, "change": change.to_dict(), "content_hash": change.content_hash(),
                   "sample_rows": int(sample_rows), "source": source or {}, "history": [],
                   "evaluation": None, "evaluations": [], "card_id": None, "cards": [],
                   "created": time.time()})
    return transition(store, run_id, State.DRAFTED, actor=change.agent, attempt=1)


def set_change(store: BridgeStore, run_id: str, change: Change) -> dict[str, Any]:
    """A redraft. Only a Drafted run takes a new change."""
    change.validate()
    run = store.run(run_id)
    if run["state"] != State.DRAFTED:
        raise GateError("only a drafted run takes a new change")
    if change.requested_by != run["requested_by"] or change.layer != run["layer"]:
        raise GateError("a redraft keeps the requester and the layer")
    run.update(change=change.to_dict(), content_hash=change.content_hash(), tables=change.tables())
    store.put_run(run)
    store.audit(kind="draft", run_id=run_id, actor=change.agent, status="drafted", attempt=run["attempt"],
                content_hash=run["content_hash"])
    return run


def record_evaluation(store: BridgeStore, run_id: str, scores: dict[str, Any], actor: str) -> dict[str, Any]:
    run = store.run(run_id)
    if scores.get("content_hash") != run["content_hash"]:
        raise GateError("the scores are for another version of this change")
    run["evaluation"] = scores
    run["evaluations"].append({"attempt": run["attempt"], "cycle": run["cycle"], "passed": scores["passed"],
                               "failed": [g for g, s in scores["gates"].items() if not s["passed"]],
                               "evidence": scores["evidence"], "content_hash": scores["content_hash"],
                               "note": run["change"].get("note", "")})
    store.put_run(run)
    return transition(store, run_id, State.EVALUATED, actor=actor, passed=scores["passed"],
                      evidence=scores["evidence"])


def retry(store: BridgeStore, run_id: str, actor: str) -> dict[str, Any]:
    run = store.run(run_id)
    if run["state"] != State.EVALUATED or (run["evaluation"] or {}).get("passed"):
        raise GateError("only a failed evaluation loops back")
    if run["attempt"] >= MAX_ATTEMPTS:
        raise GateError(f"{MAX_ATTEMPTS} attempts are spent: escalate it as stuck")
    out = transition(store, run_id, State.DRAFTED, actor=actor, reason="below threshold, retry",
                     attempt=run["attempt"] + 1)
    out["attempt"] = run["attempt"] + 1
    store.put_run(out)
    return out


# ---------------------------------------------------------------- the sandbox

def tag_of(pii: dict[str, str], table: str, column: str) -> str | None:
    """A tag is by column name, or by `table.column` when only that table makes it personal."""
    return pii.get(f"{table}.{column}") or pii.get(column)


class Staged:
    """A change run in its own in-memory catalog. Close it when the evaluator is done."""

    def __init__(self, con: duckdb.DuckDBPyConnection, schema: str, bronze: dict[str, pa.Table],
                 tables: dict[str, dict[str, Any]], errors: dict[str, str]):
        self.con, self.schema, self.bronze, self.tables, self.errors = con, schema, bronze, tables, errors

    @property
    def inputs(self) -> dict[str, int]:
        return {n: t.num_rows for n, t in self.bronze.items()}

    def rows(self, table: str, limit: int | None = None) -> list[dict[str, Any]]:
        if table not in self.tables:
            return []
        sql = f'select * from "{table}"' + (f" limit {int(limit)}" if limit else "")
        cur = self.con.execute(sql)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def raw_pii(self, pii: dict[str, str]) -> dict[str, str]:
        """{value: class} for every value of a PII-tagged column in the bronze sample."""
        out: dict[str, str] = {}
        for table, t in self.bronze.items():
            for name in t.column_names:
                cls = tag_of(pii, table, name)
                if cls:
                    out.update({str(v): cls for v in t.column(name).to_pylist() if v is not None})
        return out

    def pii_columns(self, table: str, pii: dict[str, str]) -> dict[str, str]:
        """{column: class} for an output table. A column is PII by its name, or because its
        values are raw PII values from bronze, so a rename carries nothing past the gate."""
        raw = self.raw_pii(pii)
        rows = self.rows(table)
        out: dict[str, str] = {}
        for col in self.tables.get(table, {}).get("columns", []):
            name = col["name"]
            if tag_of(pii, table, name):
                out[name] = tag_of(pii, table, name)
                continue
            hit = next((raw[str(r[name])] for r in rows if r.get(name) is not None and str(r[name]) in raw), None)
            if hit:
                out[name] = hit
        return out

    def samples(self, pii: dict[str, str], n: int = 5) -> dict[str, Any]:
        """Before and after rows for the card, with every PII column masked. The card goes
        to a human inbox, so it must not leak what the change was meant to protect."""
        def mask(row: dict[str, Any], cols: dict[str, str] | set[str]) -> dict[str, Any]:
            return {k: ("[masked]" if k in cols and v is not None else _plain(v)) for k, v in row.items()}
        before = {name: [mask(r, {c for c in t.column_names if tag_of(pii, name, c)}) for r in t.slice(0, n).to_pylist()] for name, t in sorted(self.bronze.items())}
        after = {t: [mask(r, self.pii_columns(t, pii)) for r in self.rows(t, n)] for t in sorted(self.tables)}
        return {"before": before, "after": after}

    def close(self) -> None:
        self.con.close()


def _plain(v: Any) -> Any:
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def sample(bronze: dict[str, pa.Table], rows: int) -> dict[str, pa.Table]:
    return {name: t.slice(0, max(0, int(rows))) for name, t in bronze.items()}


def stage(change: Change | dict[str, Any], bronze: dict[str, pa.Table], run_id: str,
          sample_rows: int = SAMPLE_ROWS, upstream: dict[str, dict[str, str]] | None = None) -> Staged:
    """Run the models on a sample in `sandbox_<run>`, a catalog that lives in memory and
    dies with the connection. External access is off before any model runs.

    `upstream` holds the live models of the layers below, by layer. They run first on the
    same sample, under the names a run gives them (`silver_<table>`), so a gold mart stages
    over the silver it will read. Only the change's own models are scored."""
    change = Change.from_dict(change) if isinstance(change, dict) else change
    change.validate()
    schema = f"sandbox_{re.sub(r'[^a-z0-9_]', '_', run_id.lower())}"
    taken = sample(bronze, sample_rows)
    con = duckdb.connect(":memory:")
    try:
        apply_limits(con)
        con.execute(f'attach \':memory:\' as "{schema}"')
        con.execute(f'use "{schema}"')
        for name, t in sorted(taken.items()):
            if not _IDENT.fullmatch(name):
                raise GateError(f"bad source name {name!r}")
            con.register(f"_in_{name}", t)
            con.execute(f'create view "bronze_{name}" as select * from "_in_{name}"')
        con.execute(f'create schema if not exists "{change.layer}"')
        con.execute("set enable_external_access = false")
        con.execute("set lock_configuration = true")
        tables: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        below = [layer for layer in LAYERS if LAYERS.index(layer) < LAYERS.index(change.layer)]
        for layer in below:
            for file_name, sql in sorted((upstream or {}).get(layer, {}).items()):
                table = model_table(file_name)
                if not _MODEL_FILE.fullmatch(file_name) or not _IDENT.fullmatch(table):
                    raise GateError(f"bad upstream model file name {file_name!r}")
                try:
                    con.execute(f'create table "{layer}_{table}" as {guard_select(sql)}')
                except (duckdb.Error, SqlRejected) as e:
                    errors[f"{layer}/{file_name}"] = f"the live {layer} model did not run ({type(e).__name__})"
        for file_name in sorted(change.models):
            table = model_table(file_name)
            try:
                con.execute(f'create table "{table}" as {change.models[file_name]}')
                con.execute(f'create view "{change.layer}"."{table}" as select * from "{table}"')
                con.execute(f'create view "{change.layer}_{table}" as select * from "{table}"')
            except duckdb.Error as e:  # DuckDB's text can quote a cell, so only its kind leaves
                errors[file_name] = f"the model did not run ({type(e).__name__})"
                continue
            cols = con.execute(f"describe \"{table}\"").fetchall()
            n = con.execute(f'select count(*) from "{table}"').fetchone()[0]
            tables[table] = {"rows": int(n), "columns": [{"name": c[0], "type": str(c[1]).lower()} for c in cols]}
    except Exception:
        con.close()
        raise
    return Staged(con, schema, taken, tables, errors)


# ---------------------------------------------------------------- the card

def _live_for(live: dict[str, str], name: str) -> tuple[str, str]:
    """The live file that builds this file's table. Its number can differ: a redraft renumbers."""
    if name in live:
        return name, live[name]
    old = next((n for n in sorted(live) if model_table(n) == model_table(name)), None)
    return (old, live[old]) if old else (name, "")


def _diff(live: dict[str, str], models: dict[str, str]) -> dict[str, str]:
    out = {}
    for name in sorted(models):
        was, old = _live_for(live, name)
        if old == models[name]:
            continue
        out[name] = "".join(difflib.unified_diff(old.splitlines(True), models[name].splitlines(True),
                                                 fromfile=f"live/{was}", tofile=f"staged/{name}"))
    return out


def _base(live: dict[str, str], models: dict[str, str]) -> dict[str, str]:
    """What each table of this change replaces, by hash. The card carries it."""
    return {model_table(n): hashlib.sha256(_live_for(live, n)[1].encode()).hexdigest() for n in models}


STALE = "the live models changed after this card was made. Reject it with a reason, and the agent drafts again"


STALE_READING = ("another way to read a file was approved after this card was made, and this card would undo it. "
                 "Reject it with a reason, and the agent drafts again")


def moved(card: dict[str, Any], live: dict[str, str], models: dict[str, str]) -> bool:
    """Would this change overwrite something nobody saw on the card? A table that already
    holds the change itself does not count, so a promotion that died halfway can finish."""
    was, now = card.get("base") or {}, _base(live, models)
    new = {model_table(n): hashlib.sha256(sql.encode()).hexdigest() for n, sql in models.items()}
    return any(now[t] not in (was.get(t), new[t]) for t in now)


NO_LEDGER = "the record of what was approved cannot be read, so I change nothing and load nothing"


def approved_reads(store: BridgeStore) -> dict[str, dict[str, Any] | None]:
    """{source: the reading a person approved its live model for}, from the promotions in the order
    they happened. None where a model went live and no reading is on record for it: a card or a
    promotion from before readings were kept, or a promotion whose row is gone."""
    return _promotions(store)[0]


def _promotions(store: BridgeStore) -> tuple[dict[str, dict[str, Any] | None], dict[str, float]]:
    """(the approved readings, when each source was last promoted)."""
    try:
        return _read_promotions(store)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise GateError(NO_LEDGER) from e


def _read_promotions(store: BridgeStore) -> tuple[dict[str, dict[str, Any] | None], dict[str, float]]:
    out: dict[str, dict[str, Any] | None] = {}
    last: dict[str, float] = {}     # when each source was last promoted with a row to show for it
    runs = {r["run_id"]: r for r in store.runs()}

    def live_since(run: dict[str, Any]) -> float | None:
        return max((h["ts"] for h in run["history"] if h["to"] == State.PROMOTED), default=None)

    promoted = set()
    for row in store._lines("idempotency.jsonl"):
        if row["key"].startswith("promote:"):
            done = row["result"]
            promoted.add(done["run_id"])
            reads = {**dict.fromkeys(map(model_table, done["files"])), **(done.get("reads") or {})}
            out.update(reads)
            # The row's own time. A row from before it had one counts only once its run said so.
            at = done.get("ts") or (live_since(runs[done["run_id"]]) if done["run_id"] in runs else None)
            last.update(dict.fromkeys(reads, at or 0))
    for run in runs.values():
        at = live_since(run)
        if run["run_id"] not in promoted and at is not None:
            out.update({t: None for t in run["tables"] if last.get(t, 0) < at})
    return out, last


def _read_base(approved: dict[str, dict[str, Any] | None], reads: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {s: approved[s] for s in reads if s in approved}


def reading_moved(store: BridgeStore, card: dict[str, Any], reads: dict[str, dict[str, Any]]) -> bool:
    """Was another reading approved since this card was made? The SQL can be the same, so moved()
    does not see it, and the card says nothing about the reading it would bring back."""
    was, now = card.get("read_base") or {}, _read_base(approved_reads(store), reads)
    return any(now[s] != reads[s] and (s not in was or now[s] != was[s]) for s in now)


def half_live(store: BridgeStore, live: Callable[[str], dict[str, str]]) -> set[str]:
    """The sources of an approved change that wrote its models and died before its row. A later
    promotion of the same source settles it, so a card nobody can finish holds nothing for good."""
    out: set[str] = set()
    _, last = _promotions(store)
    for run in store.runs():
        if run["state"] == State.APPROVED and not store.idempotent(f"promote:{run['run_id']}:{run['content_hash']}"):
            if partly_live(store.card(run["card_id"]), live(run["layer"]), run["change"]["models"]):
                since = run.get("wrote_at") or float("inf")  # its last try to write, not its approval
                out |= {s for s in run["change"].get("reads") or run["tables"] if last.get(s, 0) < since}
    return out


def reads_changed(approved: dict[str, dict[str, Any] | None], reads: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{source: {was, now}} for each source with an approved model that is now read another way."""
    return {s: {"was": approved[s], "now": now} for s, now in sorted(reads.items())
            if s in approved and approved[s] != now}


def package_card(store: BridgeStore, run_id: str, staged: Staged, scores: dict[str, Any],
                 live_models: dict[str, str], pii: dict[str, str], actor: str = "agent:supervisor") -> dict[str, Any]:
    with store.locked():
        return _package_card(store, run_id=run_id, staged=staged, scores=scores, live_models=live_models, pii=pii, actor=actor)


def _package_card(store: BridgeStore, run_id: str, staged: Staged, scores: dict[str, Any],
                 live_models: dict[str, str], pii: dict[str, str], actor: str = "agent:supervisor") -> dict[str, Any]:
    """ONE approval card per escalation: diff, before and after samples, scores, lineage,
    compliance and evidence ids. A run whose evaluation failed escalates as stuck, with
    every attempt it made."""
    run = store.run(run_id)
    passed = bool(scores.get("passed"))
    if not passed and run["attempt"] < MAX_ATTEMPTS:
        # A failed evaluation with attempts left loops back to the agent. Only the third
        # failure goes to a human, as stuck.
        raise GateError(f"a failed evaluation retries first ({run['attempt']} of {MAX_ATTEMPTS})")
    card_id = "card-" + hashlib.sha1(f"{run_id}:{run['cycle']}:{run['content_hash']}".encode()).hexdigest()[:12]
    existing = next((c for c in store.cards() if c["card_id"] == card_id), None)
    if existing:
        return existing
    with store.tracer.span("supervisor.package_card", run_id=run_id, card_id=card_id) as sp:
        change = run["change"]
        card = {
            "card_id": card_id, "run_id": run_id, "kind": "promotion" if passed else "stuck",
            "layer": run["layer"], "agent": run["agent"], "requested_by": run["requested_by"],
            "chosen_by": change.get("chosen_by") or [],
            "content_hash": run["content_hash"], "tables": run["tables"],
            "diff": _diff(live_models, change["models"]),
            "base": _base(live_models, change["models"]),
            "read_base": _read_base(approved_reads(store), change.get("reads") or {}),
            "reads_changed": reads_changed(approved_reads(store), change.get("reads") or {}),
            "samples": staged.samples(pii),
            "staged": {"schema": staged.schema, "inputs": staged.inputs, "tables": staged.tables,
                       "errors": staged.errors},
            "scores": {g: {k: v for k, v in s.items()} for g, s in scores["gates"].items()},
            "passed": passed,
            "lineage": {**scores["gates"]["lineage"], "contract": change.get("contract", {})},
            "compliance": scores["gates"]["compliance"],
            "evidence": scores["evidence"],
            "attempts": run["evaluations"],
            "purpose": change.get("purpose", ""),
            "note": change.get("note", ""),
            "decision": None, "created": time.time(),
        }
        store.append_card(card)
        run["card_id"] = card_id
        run["cards"].append(card_id)
        store.put_run(run)
        sp.set(kind=card["kind"])
    transition(store, run_id, State.ESCALATED, actor=actor, card_id=card_id, card_kind=card["kind"],
               evidence=scores["evidence"])
    return card


# ---------------------------------------------------------------- the human decision

def _check_decider(by: str, role: str, card: dict[str, Any], approving: bool) -> None:
    if not isinstance(by, str) or not by.strip():
        raise GateError("a decision names the human who made it")
    if auth.is_agent(by) or by == card.get("agent"):
        raise GateError("an agent cannot sign a decision")
    if approving and by == card.get("requested_by"):
        raise GateError("the requester cannot approve their own change")
    if approving and UNKNOWN in (card.get("chosen_by") or []):
        raise GateError("what this draft is made from changed after it was asked for, and I have no record of who "
                        "changed it, so nobody can approve it. Start a new run. If the new card says the same, put the approved "
                        "layout back and change it again")
    if approving and by in (card.get("chosen_by") or []):
        raise GateError("you changed the choices or the sources this draft was made from, so you cannot approve it. Another admin "
                        "can. Or start a new run yourself, and let someone else approve that one. If you both changed how a file "
                        "is read, put the approved layout back first, and let one of you make the whole change")
    if role not in ROLES or not at_least(role, APPROVER_ROLE):
        raise GateError(f"approving a promotion needs the {APPROVER_ROLE} role")


def live_already(live: dict[str, str], models: dict[str, str]) -> bool:
    return all(live.get(n) == sql for n, sql in models.items())


def partly_live(card: dict[str, Any], live: dict[str, str], models: dict[str, str]) -> bool:
    """Did any table of this change go live already? A killed promotion can leave some."""
    was, now = card.get("base") or {}, _base(live, models)
    new = {model_table(n): hashlib.sha256(sql.encode()).hexdigest() for n, sql in models.items()}
    return any(now[t] == new[t] != was.get(t) for t in now)


def unfinished(card: dict[str, Any], run: dict[str, Any]) -> bool:
    """Approved by a person, and not live yet."""
    return ((card.get("decision") or {}).get("decision") == "approve" and run.get("card_id") == card["card_id"]
            and run["state"] in (State.ESCALATED, State.APPROVED))


def permit(run: dict[str, Any], policy: dict[str, Any], actor: str | None = None) -> Any:
    """What the workspace's policy says about promoting this run. Deny is the default."""
    actor = actor or run["agent"]
    return PolicyEngine(policy or {}).authorize(
        actor, f"action:bridge.promote.{run['layer']}",
        {"principal": actor, "layer": run["layer"], "tables": run["tables"], "now": _now()})


def decide(store: BridgeStore, card_id: str, by: str, role: str, decision: str, content_hash: str,
           reason: str = "") -> dict[str, Any]:
    with store.locked():
        return _decide(store, card_id=card_id, by=by, role=role, decision=decision, content_hash=content_hash, reason=reason)


def _decide(store: BridgeStore, card_id: str, by: str, role: str, decision: str, content_hash: str,
           reason: str = "") -> dict[str, Any]:
    if decision not in ("approve", "reject"):
        raise GateError("decision must be approve or reject")
    try:
        store.audit_rows()
    except ValueError as e:  # the run would move first and its audit row would then fail
        raise GateError("this workspace's audit log cannot be read, so I recorded nothing") from e
    card = store.card(card_id)
    run = store.run(card["run_id"])
    if unfinished(card, run) and decision == "approve" and content_hash == card["content_hash"]:
        # Approved already, and the promotion did not finish. This wakes it and signs nothing:
        # the first approval stands. The second person must still be one who could approve.
        _check_decider(by, role, card, approving=True)
        if run["state"] == State.ESCALATED:  # it died between the card and the transition
            transition(store, run["run_id"], State.APPROVED, actor=card["decision"]["by"], card_id=card_id,
                       approved_by=card["decision"]["by"])
        store.audit(kind="retry", run_id=run["run_id"], actor=by, status="retry", card_id=card_id)
        return card["decision"]
    # An approval that never went live can be taken back, or its card would wait for ever.
    if card.get("decision") is not None and not (unfinished(card, run) and decision == "reject"):
        raise GateError("this card is already decided")
    _check_decider(by, role, card, approving=decision == "approve")
    if not (content_hash == card["content_hash"] == run["content_hash"]):
        raise GateError("the hash you signed is not the change on this card")
    if run["state"] not in (State.ESCALATED, State.APPROVED) or run.get("card_id") != card_id:
        raise GateError("this card is not the one waiting on this run")
    ev = run.get("evaluation") or {}
    if decision == "approve" and not (ev.get("passed") and ev.get("content_hash") == content_hash):
        raise GateError("a change whose evaluation failed cannot be approved")
    if decision == "reject" and not str(reason).strip():
        raise GateError("a rejection carries a reason for the agent")
    rec = {"decision": decision, "by": by, "role": role, "content_hash": content_hash,
           "reason": str(reason)[:500], "ts": _now()}
    with store.tracer.span("bridge.decide", run_id=run["run_id"], card_id=card_id, decision=decision, by=by):
        store.append_card({**card, "decision": rec})
        if decision == "approve":
            transition(store, run["run_id"], State.APPROVED, actor=by, card_id=card_id, approved_by=by)
        else:
            transition(store, run["run_id"], State.DRAFTED, actor=by, card_id=card_id, reason=rec["reason"])
            run = store.run(run["run_id"])
            run.update(cycle=run["cycle"] + 1, attempt=1, rejected=rec)
            store.put_run(run)
    return rec


# ---------------------------------------------------------------- promote, in the fixed act() order

def _file_writer(live_dir: Path) -> Callable[[str, dict[str, str]], None]:
    def write(layer: str, files: dict[str, str]) -> None:
        folder = private_dir(Path(live_dir) / layer)
        swap_models(folder, files)
    return write


def swap_models(folder: Path, files: dict[str, str]) -> None:
    """All of these models or none. A table's old file goes even when its number changed, or
    both would build it and the last one would win.

    Everything that needs disk space happens in a folder beside the models. After that there
    are only renames, forward or back, so a full disk cannot stop it halfway."""
    tables = {model_table(n) for n in files}
    side = folder.parent.parent / ".partial" / "models"  # durable state leaves a .partial folder out
    shutil.rmtree(side, ignore_errors=True)  # a killed swap leaves one
    new, kept = private_dir(side / "new"), private_dir(side / "old")
    old = [p.name for p in folder.glob("*.sql") if p.name in files or model_table(p.name) in tables]
    try:
        for name, sql in files.items():
            (new / name).write_text(sql)
            os.chmod(new / name, 0o600)
        for name in old:
            try:
                os.link(folder / name, kept / name)
            except OSError:  # a volume without hard links. Still before the first rename
                shutil.copy2(folder / name, kept / name)
        try:
            for name in files:
                (new / name).replace(folder / name)
            for name in set(old) - set(files):
                (folder / name).unlink()
        except BaseException:
            for name in set(files) - set(old):
                (folder / name).unlink(missing_ok=True)
            for name in old:
                (kept / name).replace(folder / name)
            raise
    finally:
        shutil.rmtree(side, ignore_errors=True)


def promote(store: BridgeStore, run_id: str, policy: dict[str, Any], live_dir: Path | None = None,
            writer: Callable[[str, dict[str, str]], None] | None = None,
            actor: str | None = None, live: Callable[[str], dict[str, str]] | None = None) -> dict[str, Any]:
    with store.locked():
        return _promote(store, run_id=run_id, policy=policy, live_dir=live_dir, writer=writer, actor=actor, live=live)


def _promote(store: BridgeStore, run_id: str, policy: dict[str, Any], live_dir: Path | None = None,
            writer: Callable[[str, dict[str, str]], None] | None = None,
            actor: str | None = None, live: Callable[[str], dict[str, str]] | None = None) -> dict[str, Any]:
    """The sub-agent applies the approved change. Nothing here trusts the run record alone:
    the approval and the hash are checked again from the card store."""
    if writer is None:
        if live_dir is None:
            raise GateError("promote needs a live folder or a writer")
        writer = _file_writer(live_dir)
    run = store.run(run_id)
    actor = actor or run["agent"]
    steps: list[str] = []

    def refuse(step: str, why: str) -> None:
        store.audit(kind="promote", run_id=run_id, actor=actor, status="refused", step=step, reason=why)
        raise GateError(why)

    with store.tracer.span("bridge.promote", run_id=run_id, actor=actor, layer=run["layer"]) as sp:
        # 1. idempotency
        key = f"promote:{run_id}:{run['content_hash']}"
        steps.append("idempotency")
        prior = store.idempotent(key)
        # A run that is still approved died after its write. The key alone proves nothing then:
        # the models may have been written over since, and in that case it goes the whole way again.
        done = run["state"] != State.APPROVED or live is None or live_already(live(run["layer"]), run["change"]["models"])
        if prior and done:
            sp.event("idempotent_replay", key=key)
            if run["state"] == State.APPROVED:  # it died after the change went live, before the run said so
                transition(store, run_id, State.PROMOTED, actor=actor, approved_by=prior["approved_by"])
            return {**prior, "replayed": True}
        # 2. policy, before anything about the change is read
        steps.append("policy")
        decision = permit(run, policy, actor)
        if not decision.allowed:
            sp.event("policy.denied", rule=decision.reason)
            store.audit(kind="promote", run_id=run_id, actor=actor, status="denied", step="policy",
                        reason=decision.reason)
            return {"status": "denied", "reason": decision.reason, "steps": steps, "run_id": run_id}
        sp.event("policy.allowed", rule=decision.reason)
        # 3. params
        steps.append("params")
        try:
            change = Change.from_dict(run["change"])
            change.validate()
        except (GateError, TypeError) as e:
            refuse("params", f"invalid change: {e}")
        # 4. preconditions
        steps.append("preconditions")
        if run["state"] != State.APPROVED:
            refuse("preconditions", f"promote needs the run Approved, and it is {run['state']}")
        ev = run.get("evaluation") or {}
        if not (change.content_hash() == run["content_hash"] == ev.get("content_hash")):
            refuse("preconditions", "the change no longer matches the hash that was evaluated")
        if not ev.get("passed"):
            refuse("preconditions", "the evaluation did not pass")
        # 5. approval, from the card store, checked again
        steps.append("approval")
        try:
            card = store.card(run.get("card_id") or "")
        except GateError:
            refuse("approval", "there is no card for this run")
        d = card.get("decision") or {}
        if d.get("decision") != "approve":
            refuse("approval", "there is no human approval on this card")
        try:
            _check_decider(d.get("by", ""), d.get("role", ""), card, approving=True)
        except GateError as e:
            refuse("approval", str(e))
        if not (d.get("content_hash") == card["content_hash"] == change.content_hash()):
            refuse("approval", "the approval signed another hash")
        if live is not None and moved(card, live(change.layer), change.models):
            refuse("approval", STALE)  # the person approved a diff against models that are gone
        if reading_moved(store, card, change.reads):
            refuse("approval", STALE_READING)
        # 6. edits
        steps.append("edits")
        # If it dies between here and its row, this says when its models may have gone live.
        store.put_run({**store.run(run_id), "wrote_at": time.time()})
        writer(change.layer, dict(change.models))
        # 7. outbox
        steps.append("outbox")
        ob = {"id": f"ob-{uuid.uuid4().hex[:10]}", "run_id": run_id, "layer": change.layer,
              "files": sorted(change.models), "content_hash": change.content_hash(), "status": "pending",
              "ts": time.time()}
        store.append_outbox(ob)
        # 8. audit
        steps.append("audit")
        row = store.audit(kind="promote", run_id=run_id, actor=actor, status="promoted", approved_by=d["by"],
                          content_hash=change.content_hash(), files=sorted(change.models), outbox=ob["id"],
                          evidence=ev.get("evidence", []))
        result = {"status": "promoted", "steps": steps, "run_id": run_id, "approved_by": d["by"],
                  "files": sorted(change.models), "audit_seq": row["seq"], "outbox": ob["id"],
                  "reads": change.reads, "ts": time.time()}
        store.remember(key, result)
        transition(store, run_id, State.PROMOTED, actor=actor, approved_by=d["by"])
        sp.set(status="promoted")
        return result


def observe(store: BridgeStore, run_id: str, monitors: list[str], actor: str = "agent:supervisor") -> dict[str, Any]:
    run = transition(store, run_id, State.OBSERVED, actor=actor, monitors=monitors)
    run["monitors"] = list(monitors)
    store.put_run(run)
    return run


def reopen(store: BridgeStore, run_id: str, reason: str, actor: str = "agent:supervisor") -> dict[str, Any]:
    """A breach reopens the item. It never quietly patches production."""
    run = transition(store, run_id, State.DRAFTED, actor=actor, reason=reason)
    run.update(cycle=run["cycle"] + 1, attempt=1, reopened=reason)
    store.put_run(run)
    return run
