"""The promotion gate's routes: the run board, the approval cards, a silver run, and the decision.

They sit under /workspaces/{name}/..., so the app gate scopes every one to the caller's
org before a handler runs. The store lives in the workspace folder, which only this org
can name. A card or run id from another org answers what an id nobody has answers.

The decision takes the approver from the session, never from the body. The gate then
refuses an agent, the requester and a stale hash on its own, so a dev open server with
no sessions still cannot approve its own change.
"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .. import auth
from .. import workspaces_tenant as wt
from ..config import private_dir
from ..ingest import silver_draft as sd
from ..legacy import IngestError, read_upload, reading
from ..packs import list_packs
from ..tenancy.models import Ctx, at_least
from ..tenancy.service import role_in
from . import evaluate, gate, permits, supervisor

router = APIRouter()
log = logging.getLogger("ironwright.bridge")
CtxDep = Annotated[Ctx, Depends(auth.ctx)]
NO_CARD = "no such card"
NO_PERMIT = ("this workspace's policy does not let the agent promote into {layer}, so I recorded nothing. "
             "The card still waits here. Permit it on the Run board first. The rule is action:bridge.promote.{layer} "
             "for {agent}")
READ_AGAIN = ("how {sources} is read changed after this card was made, so an approval would not let it run. "
              "Reject it with a reason, and the agent drafts again")
GONE = "the person who asked for this change can no longer ask for one in your org, so it cannot be approved"
TRY_AGAIN = "your approval is kept, and the promotion did not finish. Open the card and try again"
NOT_HERE = "the bridge runs on a workspace built from your own uploads"


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # A test on a handful of rows proves nothing, and the requester picks this number.
    sample_rows: int = Field(default=gate.SAMPLE_ROWS, ge=gate.SAMPLE_ROWS, le=5000)


class PermitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layer: str = Field(max_length=32)
    allow: bool


class DecideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str
    content_hash: str = Field(max_length=64)
    reason: str = Field(default="", max_length=500)


def _folder(c: Ctx, name: str) -> Path | None:
    """The folder of one of this org's uploaded workspaces, or None. The gate already
    answered for every name this org cannot see, so None here is a demo pack or a
    generated organization, which have no bridge yet."""
    if name in list_packs():
        return None
    try:
        return wt._existing(c.org_id, name)
    except FileNotFoundError:
        return None


def _store(c: Ctx, name: str) -> gate.BridgeStore | None:
    d = _folder(c, name)
    if d is None:
        return None
    if not (d / "bridge").exists():
        return None
    return gate.BridgeStore(d / "bridge")


def _writer(d: Path):
    def write(layer: str, files: dict[str, str]) -> None:
        wt._models({layer: files})              # the same checks a workspace create runs
        folder = private_dir(d / "models" / layer)
        gate.swap_models(folder, files)
    return write


def _supervisor(c: Ctx, name: str, store: gate.BridgeStore, sample_rows: int,
                run: dict[str, Any] | None = None) -> supervisor.Supervisor:
    d = _folder(c, name)
    if d is None:
        raise HTTPException(422, NOT_HERE)
    try:
        pack = wt.load_workspace(c.org_id, name)
        raw, saved = sd.drafted_from(c.org_id, name)
        if saved is None:
            raise HTTPException(422, "this workspace has no silver draft yet: queue a silver_draft job first")
        spec = wt._normalize(c.org_id, raw, wt._read_models(d))
        agent = supervisor.SilverBuilder(saved["draft"], spec, saved["declined"],
                                         sd.live_renames(saved["renames"], spec["sources"], saved["renames"]))
        bronze = {s["name"]: read_upload(s) for s in spec["sources"]}
    except (sd.DraftError, IngestError, wt.WorkspaceError) as e:
        raise HTTPException(422, str(e)) from e

    made_from = sd.fingerprint(raw.get("sources"), saved)
    # The Map step can rename a column. Its tag goes with it.
    pii = evaluate.pii_tags(bronze)
    for source, renames in (saved["renames"] or {}).items():
        for old, new in renames.items():
            cls = gate.tag_of(pii, source, old)
            if cls:
                pii[f"{source}.{new}"] = cls

    def live() -> dict[str, str]:
        folder = d / "models" / "silver"
        return {p.name: p.read_text() for p in sorted(folder.glob("*.sql"))} if folder.is_dir() else {}

    by = (run or {}).get("requested_by") or c.principal
    try:
        approved = gate.approved_reads(store)
    except gate.GateError as e:
        raise HTTPException(422, str(e)) from e
    moved = gate.reads_changed(approved, {s["name"]: reading(s) for s in spec["sources"]})
    # Whoever moved the names since the approval may ask for the card and never approve it.
    authors = {who for s, r in moved.items() for who in sd.movers(saved, s, r["was"], r["now"])} - {by}
    return supervisor.Supervisor(store, agent, bronze, policy=pack.policies, writer=_writer(d),
                                 live_models=live, sample_rows=sample_rows, pii=pii,
                                 source={"kind": "silver_draft", "workspace": name, "choices": saved.get("rev", 0), "inputs": made_from},
                                 chosen_by=sorted({*_chose_since(saved, made_from, run), *authors}))


def _chose_since(saved: dict[str, Any], made_from: str, run: dict[str, Any] | None) -> list[str]:
    """Who changed what a draft is made from after this run was asked for. The requester answers
    for things as they stood then. A later change is somebody else's work, and they may not
    approve it. If something changed and nobody's name is on it, nobody may."""
    asked = (run or {}).get("source") or {}
    if run is None or asked.get("inputs") == made_from:
        return []
    since = asked.get("choices")
    if since is None or saved.get("inputs") != made_from:
        return [gate.UNKNOWN]
    return [w for w, rev in (saved.get("chose") or {}).items() if rev > since] or [gate.UNKNOWN]


@router.get("/workspaces/{name}/bridge/board")
def get_board(name: str, c: CtxDep) -> dict[str, Any]:
    here = _folder(c, name) is not None
    return {**supervisor.board(_store(c, name)), "permits": permits.states(c.org_id, name) if here else []}


@router.post("/workspaces/{name}/bridge/permits")
def post_permit(name: str, body: PermitBody, c: CtxDep) -> dict[str, Any]:
    if _folder(c, name) is None:
        raise HTTPException(422, NOT_HERE)
    try:
        return permits.change(c.org_id, name, body.layer, body.allow, c.principal)
    except (gate.GateError, wt.WorkspaceError) as e:
        raise HTTPException(422, str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(422, permits.NO_WORKSPACE_READ) from e


@router.get("/workspaces/{name}/bridge/audit")
def get_audit(name: str, c: CtxDep, limit: Annotated[int, Query(ge=1, le=500)] = 50) -> dict[str, Any]:
    """The gate's own hash chain, newest first. The supervisor's steps are counted and not
    listed: they say what ran, and the other rows say who decided what."""
    store = _store(c, name)
    if store is None:
        return {"intact": True, "total": 0, "rows": []}
    keep = ("seq", "ts", "actor", "kind", "status", "layer", "run_id", "card_id", "approved_by", "reason", "hash")
    with store.locked():
        rows, intact = store.audit_report()
    listed = [{k: r.get(k) for k in keep} for r in reversed(rows) if r.get("kind") != "step"]
    return {"intact": intact, "total": len(rows), "rows": listed[:limit]}


@router.get("/workspaces/{name}/bridge/cards")
def get_cards(name: str, c: CtxDep) -> list[dict[str, Any]]:
    store = _store(c, name)
    if store is None:
        return []
    return [{k: v for k, v in card.items() if k not in ("samples", "diff", "staged")} for card in store.cards()]


@router.get("/workspaces/{name}/bridge/cards/{card_id}")
def get_card(name: str, card_id: str, c: CtxDep) -> dict[str, Any]:
    store = _store(c, name)
    try:
        if store is None:
            raise gate.GateError("no such card")
        card = store.card(card_id)
        run = store.run(card["run_id"])
        return {**card, "unfinished": gate.unfinished(card, run), "permit": _permit(c, name, run)}
    except gate.GateError as e:
        raise HTTPException(404, NO_CARD) from e


@router.post("/workspaces/{name}/bridge/runs", status_code=201)
def post_run(name: str, body: RunBody, c: CtxDep) -> dict[str, Any]:
    d = _folder(c, name)
    if d is None:
        raise HTTPException(422, NOT_HERE)
    store = gate.BridgeStore(d / "bridge")
    sup = _supervisor(c, name, store, body.sample_rows)
    try:
        return sup.start(requested_by=c.principal)
    except gate.GateError as e:
        raise HTTPException(422, str(e)) from e


@router.post("/workspaces/{name}/bridge/cards/{card_id}/decide")
def post_decide(name: str, card_id: str, body: DecideBody, c: CtxDep) -> dict[str, Any]:
    # A permit taken back while this decides must stop it, so the two take turns.
    d = _folder(c, name)
    with wt.governed_lock(d) if d is not None else nullcontext():
        return _decide(name, card_id, body, c)


def _permit(c: Ctx, name: str, run: dict[str, Any]) -> dict[str, Any] | None:
    """What the policy says about this very change. None when a file cannot be read."""
    try:
        decision = gate.permit(run, wt.load_workspace(c.org_id, name).policies)
    except (wt.WorkspaceError, FileNotFoundError):
        return None
    return {"allowed": decision.allowed, "reason": decision.reason}


def _decide(name: str, card_id: str, body: DecideBody, c: Ctx) -> dict[str, Any]:
    store = _store(c, name)
    try:
        if store is None:
            raise gate.GateError("no such card")
        card = store.card(card_id)
    except gate.GateError as e:
        raise HTTPException(404, NO_CARD) from e
    # Build what resumes the run first: a decision recorded with nothing able to act on it
    # would leave the run Approved with no route to wake it.
    run = store.run(card["run_id"])
    sup = _supervisor(c, name, store, run["sample_rows"], run)
    if body.decision == "approve":
        _could_promote(c, name, card, run, sup)
    elif gate.unfinished(card, run):
        now = card, sup.live_models(run["layer"]), run["change"]["models"]
        # Only when a retry can finish it. Otherwise the card would refuse both answers.
        if gate.partly_live(*now) and not gate.moved(*now) and not gate.reading_moved(store, card, run["change"].get("reads") or {}):
            raise HTTPException(422, "this change is live already, or part of it is. Try again, and I finish it")
    try:
        rec = gate.decide(store, card_id, by=c.principal, role=c.role, decision=body.decision,
                          content_hash=body.content_hash, reason=body.reason)
    except gate.GateError as e:
        raise HTTPException(422, str(e)) from e
    return {"decision": rec, "run": _resume(sup, store, card["run_id"])}


def _could_promote(c: Ctx, name: str, card: dict[str, Any], run: dict[str, Any], sup: supervisor.Supervisor) -> None:
    """Everything that would refuse the promotion anyway, asked before an approval is spent."""
    if not gate.permit(run, sup.policy).allowed:
        raise HTTPException(422, NO_PERMIT.format(layer=run["layer"], agent=run["agent"]))
    if not auth.dev_open():
        role = role_in(card["requested_by"].removeprefix("user:"), c.org_slug)
        if role is None or not at_least(role, gate.APPROVER_ROLE):
            raise HTTPException(422, GONE)
    if gate.moved(card, sup.live_models(run["layer"]), run["change"]["models"]):
        raise HTTPException(422, gate.STALE)
    if gate.reading_moved(sup.store, card, run["change"].get("reads") or {}):
        raise HTTPException(422, gate.STALE_READING)
    # Only before it is signed: a promotion that did not finish must stay possible to finish,
    # and a run checks the reading again anyway.
    if card.get("decision") is None:
        drafted = run["change"].get("reads") or {}
        now = {s["name"]: reading(s) for s in wt.load_workspace(c.org_id, name).spec["sources"]}
        other = sorted(s for s, r in drafted.items() if now.get(s) != r)
        if other:
            raise HTTPException(422, READ_AGAIN.format(sources=", ".join(other)))


def _resume(sup: supervisor.Supervisor, store: gate.BridgeStore, run_id: str) -> dict[str, Any]:
    """The decision is saved by now. A failure after it is part of the answer and not an error,
    because an error answer would also keep the decision out of the org's snapshot."""
    try:
        return sup.resume(run_id)
    except Exception:  # noqa: BLE001
        log.exception("bridge: run %s did not finish after its decision", run_id)
        run = store.run(run_id)
        why = {gate.State.APPROVED: TRY_AGAIN, gate.State.PROMOTED: None, gate.State.OBSERVED: None}
        return {"run_id": run_id, "state": run["state"], "card_id": run.get("card_id"), "interrupted": False,
                "refused": why.get(run["state"], "the agent could not draft again. Start a new run")}


def layer_lock(folder: Path):
    """Held while something other than the gate decides whether it may write a live model."""
    return gate.BridgeStore(folder / "bridge").locked() if (folder / "bridge").is_dir() else nullcontext()


def has_promoted(folder: Path, layer: str) -> bool:
    """Did a person approve what is live in this layer? Then only the gate may replace it."""
    if not (folder / "bridge").is_dir():
        return False
    store = gate.BridgeStore(folder / "bridge")
    return any(r["layer"] == layer and (
        r["state"] in (gate.State.PROMOTED, gate.State.OBSERVED)
        # live, and the process died before the run said so
        or r["state"] == gate.State.APPROVED and store.idempotent(f"promote:{r['run_id']}:{r['content_hash']}"))
        for r in store.runs())
