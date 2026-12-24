"""The platform spine: one app over every workspace.

Where api.create_app binds one pack for the pack-scoped REST surface, this
app is what the console talks to: list workspaces with their derived
verification level, run pipeline stages, read and decide pending approvals,
and verify the audit chain. It opens each workspace's store per request and
closes it after, so workspaces swap freely; a local single-user console
needs no pool.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import pathlib
import uuid
from collections.abc import Iterator
from typing import Annotated, Any

import duckdb
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

CONSOLE_DIST = pathlib.Path(__file__).resolve().parents[1] / "console" / "dist"

import re

from . import ask as ask_mod
from . import auth as auth_mod
from . import basepath, durable, sqlguard, verification
from . import boards as boards_mod
from . import discovery as discovery_mod
from . import escalation as escalation_mod
from . import orgpolicy as orgpolicy_mod
from . import training as training_mod
from . import workspaces as org_mod
from .asof import router as asof_router
from .auth import ctx
from .bi import router as bi_router
from .config import data_root, demo_ask_log, ensure_tenant, safe_child, write_private
from .engines import router as engines_router
from .ingest import journey_routes
from .ingest.routes import router as ingest_router
from .jobs import routes as jobs_routes
from .lake import Lakehouse
from .ontology import actions_propose as actions_mod
from .ontology.action_routes import router as action_authoring_router
from .ontology.routes import router as ontology_router
from .ontology.runtime import Ontology
from .otel_export import router as otel_router
from .packs import list_packs, load_pack
from .resolve import find as find_workspace
from .resolve import is_tenant, workspace_pack
from .scenario.spec import SpecError
from .tenancy import DEV_ORG_ID, ROLES, Ctx, byokey, quotas, visitor
from .tenancy import service as tenancy
from .tenancy.models import at_least
from .tenancy.routes_admin import router as admin_router
from .tenancy.routes_settings import router as settings_router
from .tracing import Tracer
from .workspaces_tenant import governed_lock


class RunBody(BaseModel):
    seed: int | None = None
    stages: list[str] | None = None
    wait: bool | None = None  # false: return the job id and leave it to the worker


class ActionBody(BaseModel):
    params: dict[str, Any] = {}
    actor: str = "user:console"
    on_behalf_of: str | None = None
    idempotency_key: str | None = None


class DecideBody(BaseModel):
    # A demo pack signs with a name from the body (a role). A tenant workspace
    # ignores this field: the approver is the session, and nothing else.
    approved_by: str = ""
    decision: str = "approve"  # approve | deny


class QueryBody(BaseModel):
    sql: str
    limit: int = 200


class AskBody(BaseModel):
    question: str


class ReplayBody(BaseModel):
    index: int


class PolicyCheckBody(BaseModel):
    principal: str
    action: str  # e.g. "action:delist_item" or "function:vendor_sell_through"
    env: dict[str, Any] = {}


class BoardBody(BaseModel):
    title: str
    tiles: list[dict[str, Any]]


class LoginBody(BaseModel):
    email: str
    password: str


class SignupBody(BaseModel):
    email: str
    password: str
    org_name: str


class InviteBody(BaseModel):
    email: str
    role: str = "member"


class AcceptInviteBody(BaseModel):
    token: str
    password: str


class CreateOrgBody(BaseModel):
    # A spec sent under the wrong keys must not come back as a 201 and a fake store chain.
    model_config = ConfigDict(extra="forbid")

    name: str
    archetype: str = "regional_retail_chain"
    size: int = 16
    seed: int = 7


CtxDep = Annotated[Ctx, Depends(ctx)]

# Everything a tenant cannot see answers this, whether or not it exists.
NOT_FOUND = "no such resource"
RUN_HOLDS_STORE = "a run is using this workspace; try again when it is done"
# A tenant's scenario folder is "o<8 hex of org id>-<name>", at most 40 characters.
_TENANT_PREFIX_LEN = 10
_MAX_TENANT_WS_NAME = 40 - _TENANT_PREFIX_LEN
# Folders under the data root that hold every tenant. Deleting a workspace removes
# its folder, so no workspace may ever take one of these names.
_TENANT_TREE = frozenset({"tenants", "demo"})

# Writes in the sense of HTTP, reads in the sense of data. A viewer may run
# them, and a tenant may run them on a demo pack.
READ_ONLY_POSTS = frozenset({
    "/workspaces/{name}/lake/query",
    "/workspaces/{name}/governance/check",
})
# Ask on a demo pack. It still needs a member and spends that org's quota, so it is not a
# read in the sense above, and a viewer stays out. What it writes goes under the asking org.
DEMO_ASK_POSTS = frozenset({
    "/workspaces/{name}/ask",
    "/workspaces/{name}/ask/replay",
})
# The lowest role for each write. A write not listed here needs owner, so a
# route nobody thought about fails closed. Reads need viewer.
WRITE_ROLES = {
    "/workspaces/{name}/runs": "member",
    "/workspaces/{name}/ask": "member",
    "/workspaces/{name}/ask/replay": "member",
    "/workspaces/{name}/actions/{action}": "member",
    "/workspaces/{name}/boards/{slug}": "member",
    "/workspaces/{name}/boards/{slug}/run": "member",
    "/workspaces/{name}/escalations": "member",
    "/workspaces/{name}/engines/check": "member",
    "/workspaces/{name}/training/evaluate": "member",
    "/jobs": "member",
    "/jobs/{job_id}/cancel": "member",
    "/uploads": "member",
    "/uploads/{upload_id}/profile": "member",
    "/workspaces/{name}/sources/{source}/versions": "member",
    "/workspaces": "admin",
    "/workspaces/{name}": "admin",
    "/workspaces/{name}/silver/draft": "admin",
    "/workspaces/{name}/sources": "admin",
    "/workspaces/{name}/sources/{source}/spec": "admin",
    "/workspaces/{name}/actions/propose": "admin",
    "/workspaces/{name}/actions/accept": "admin",
    "/workspaces/{name}/approvals/{seq}/decide": "admin",
    "/workspaces/{name}/escalations/{esc_id}/decide": "admin",
    "/workspaces/{name}/orgpolicy/apply": "admin",
    # These send a workspace's data to a place the caller names.
    "/workspaces/{name}/otel/export": "admin",
    "/workspaces/{name}/bi/mirror": "admin",
    "/workspaces/{name}/bi": "admin",
    "/orgs/{slug}/invites": "admin",
    "/orgs/{slug}/llm-key": "admin",
    "/orgs/{slug}/members/{user_id}": "admin",  # the service keeps admins off owners
    "/orgs/{slug}/switch": "viewer",
    "/auth/logout": "viewer",
}


def _read_only_for(c: Ctx) -> bool:
    """Is a demo pack shared for this caller? The dev org owns the packs on its own server."""
    return c.org_id != DEV_ORG_ID


def _gate(request: Request) -> None:
    """The app-wide door. It runs before any handler, on every route, router or not.

    In order: who are you (401), can your org see this (404, the same answer as
    if it did not exist), is it a shared demo pack you would be writing to (403),
    does your role allow this (403).
    """
    template = getattr(request.scope.get("route"), "path", None)
    if template in auth_mod.PUBLIC_ROUTES:
        return
    c = ctx(request)
    role: str | None = c.role
    writing = request.method not in ("GET", "HEAD") and template not in READ_ONLY_POSTS
    if template.startswith("/orgs/{slug}"):
        role = tenancy.role_in(c.user_id, request.path_params["slug"])
        if role is None:
            raise HTTPException(404, NOT_FOUND)
    elif template.startswith("/workspaces/{name}"):
        name = request.path_params["name"]
        if not tenancy.can_see_workspace(c, name):
            raise HTTPException(404, NOT_FOUND)
        if writing and template not in DEMO_ASK_POSTS and _read_only_for(c) and name in list_packs():
            raise HTTPException(403, "demo packs are read only; work in your own workspace")
    if writing and not at_least(role, WRITE_ROLES.get(template, "owner")):
        raise HTTPException(403, f"your role in this org is {role}, which cannot do this")


def _utcnow() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _guard_select_only(sql: str) -> str:
    """The explorer is read-only by contract; see sqlguard for the rules."""
    try:
        return sqlguard.guard_select(sql)
    except sqlguard.SqlRejected as e:
        raise HTTPException(422, str(e)) from e


def console_page(scope: Any) -> HTMLResponse:
    """The console's index, told where it lives. The build names its assets relative to
    the page, and a <base href> fixes what "relative" means, with or without a trailing
    slash and under any prefix. The page names hashed assets, so a browser has to check
    it each time or it keeps asking for an old build."""
    base = f"{basepath.of(scope)}/console/"
    html = (CONSOLE_DIST / "index.html").read_text().replace("<head>", f'<head><base href="{base}">', 1)
    return HTMLResponse(html, headers={"cache-control": "no-cache"})


class ConsoleFiles(StaticFiles):
    """The assets themselves can stay cached. The page goes through console_page."""

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        if pathlib.PurePath(path).name in ("", "index.html") and response.status_code == 200:
            return console_page(scope)
        return response


def _source_view(src: dict[str, Any]) -> dict[str, Any]:
    """What a reader sees of a tenant source. The loaded spec holds a server path, and
    the view draws a layout as [field, width] pairs, which only fixed width has."""
    out = {"name": src["name"], "label": "your upload", "kind": src["kind"], "format": src["format"],
           "file": src["upload"].rsplit("/", 1)[-1], "upload": src["upload"], "columns": src["columns"]}
    if src["format"] == "fixed_width":
        out["layout"] = [[f["name"], f["width"]] for f in src["layout"]["fields"]]
    return out


def _shared_with(pack, c: Ctx) -> bool:
    """A demo pack's folder, which every org reads, for an org that is only visiting."""
    return not pack.is_tenant and _read_only_for(c)


def _ask_log(pack, c: Ctx) -> pathlib.Path | None:
    """Where this caller's questions are kept. On a demo pack, under the org that asked: the
    pack's folder is read by every org, and a question is that org's business. None means
    the pack's own log, which is right for a workspace of this org and for a dev server."""
    return demo_ask_log(c.org_id, pack.name) if _shared_with(pack, c) else None


def _ask_ontology(pack, log_path: pathlib.Path | None):
    """A log kept under the asking org means a visitor on a demo pack, so no shared trace either."""
    return _ontology(pack) if log_path is None else _ontology(pack, traced=False)


def _serving_pack(name: str, c: Ctx):
    """What the governed routes run on. resolve.py says which thing the name means, and a
    tenant workspace then also carries the actions a human accepted."""
    pack = workspace_pack(name, c)
    return actions_mod.servable(pack) if pack.is_tenant else pack


def _request_key(pack, actor: str, action: str, body: ActionBody) -> str | None:
    """The key a request replays under. decide() signs with approval-<seq>, so no caller may
    send one. On a tenant workspace a caller's key is theirs alone, for this action and these
    params, and no key means a new request: setting a status back again is not a replay."""
    key = body.idempotency_key
    if key and key.startswith("approval-"):
        raise HTTPException(422, "idempotency_key: a key cannot start with approval-")
    if not pack.is_tenant:
        return key
    if not key:
        return f"request:{uuid.uuid4().hex}"
    said = json.dumps([actor, action, key, body.params], sort_keys=True)
    return f"client:{hashlib.sha256(said.encode()).hexdigest()}"


def _deciding(pack):
    return governed_lock(pack.dir) if pack.is_tenant else contextlib.nullcontext()


def _requester_role(c: Ctx, actor: str) -> str | None:
    """The role the requester holds now, in this org. Gone from the org means no role."""
    if not actor.startswith("user:"):
        return None
    return tenancy.role_in(actor.removeprefix("user:"), c.org_slug)


@contextlib.contextmanager
def _ontology(pack, traced: bool = True) -> Iterator[Ontology]:
    # A tenant's reads touch only objects and links, so its lake stays closed here. The
    # worker is another process, and DuckDB holds a file lock while a run builds the store.
    # traced=False is for a visitor on a demo pack: a span names the principal, and every
    # org can read that pack's traces.
    try:
        ont = Ontology(pack, Tracer(pack.paths.ensure().traces if traced else None), attach_lake=not pack.is_tenant)
    except duckdb.IOException as e:
        if not pack.is_tenant:
            raise
        raise HTTPException(409, RUN_HOLDS_STORE) from e
    # Serving surfaces authorize against the live combined engine: hand-written
    # rules plus applied generated policy and unexpired escalation grants. The
    # batch pipeline and evals keep pack.policies alone, so planted-problem
    # ground truth stays reproducible. A tenant's engine fails out loud: staying
    # on some other engine here would be a policy decision nobody made.
    if pack.is_tenant:
        ont.policy = orgpolicy_mod.live_engine(pack.name, pack=pack)
    else:
        with contextlib.suppress(Exception):
            ont.policy = orgpolicy_mod.live_engine(pack.name)
    try:
        yield ont
    finally:
        with contextlib.suppress(Exception):
            ont.store.con.close()


def _pending_approvals(ont: Ontology) -> list[dict[str, Any]]:
    """needs_approval rows with no LATER applied row, and no later denial someone
    signed, for the same action and params. A denial the policy gave to another
    caller carries no approver, and it settles nothing. Seq order matters: an earlier settlement must not
    swallow a re-request of the same action, or the new request can never be
    decided. The audit log is the only source of truth here."""
    rows = ont.store.con.execute(
        "select seq, actor, action, status, params, approved_by from audit_log order by seq"
    ).fetchall()
    settled: dict[tuple[str, str], int] = {}
    pending: dict[tuple[str, str], dict[str, Any]] = {}
    for seq, actor, action, status, params, approved_by in rows:
        key = (action, params or "null")
        if status == "needs_approval":
            pending[key] = {"seq": seq, "actor": actor, "action": action,
                            "params": json.loads(params) if params else {}}
        elif status in ("applied", "applied_pending_sync") or (status == "denied" and approved_by):
            settled[key] = seq
    return [p for k, p in pending.items() if settled.get(k, -1) < p["seq"]]


def create_platform_app() -> FastAPI:
    byokey.check_startup()
    auth_mod.signup_mode()  # a mode nobody knows stops the boot, not the first signup
    demo_slug = visitor.demo_org()
    if demo_slug:
        visitor.reserve(demo_slug, auth_mod._now())
    # Generated docs would be public routes outside the gate, so they stay off.
    app = FastAPI(title="ironwright platform",
                  description="One spine over every workspace: runs, approvals, audit, verification.",
                  dependencies=[Depends(_gate)],
                  docs_url=None, redoc_url=None, openapi_url=None)
    # Inside BindPrincipalHeader, so it shares the request state ctx() writes to.
    app.add_middleware(durable.PersistAfterWrite)
    app.add_middleware(auth_mod.BindPrincipalHeader)

    # Before POST /workspaces/{name}/actions/{action}, which would match propose and accept.
    app.include_router(action_authoring_router)

    @app.get("/workspaces")
    def workspaces(c: CtxDep) -> list[dict[str, Any]]:
        out = []
        for name in list_packs():
            pack = load_pack(name)
            out.append({"name": name, "kind": "pack", "title": pack.title,
                        "decision": pack.spec.get("decision"),
                        "read_only": _read_only_for(c),
                        "verification": verification.derive(pack)})
        for org in org_mod.list_organizations():
            if not tenancy.can_see_workspace(c, org["name"]):
                continue
            out.append({"name": org["name"], "kind": "organization",
                        "title": org["company"],
                        "decision": f"{org['stores']} stores, {org['roles']} roles · "
                                    f"{org['archetype']} · seed {org['seed']}",
                        "verification": verification.derive_organization(None)})
        return out + journey_routes.listed(c.org_id)

    @app.post("/workspaces", status_code=201)
    def create_workspace(body: CreateOrgBody | journey_routes.CreateFromUpload, c: CtxDep) -> dict[str, Any]:
        if isinstance(body, journey_routes.CreateFromUpload):
            return journey_routes.create_from_upload(body, c)
        # Scenario folders share one namespace under the data root. A tenant's
        # get a prefix, or "name taken" would tell it another org used that name.
        if body.name in _TENANT_TREE:
            raise HTTPException(422, f"{body.name} is reserved by the platform")
        if c.org_id != DEV_ORG_ID and len(body.name) > _MAX_TENANT_WS_NAME:
            raise HTTPException(422, f"a workspace name can be at most {_MAX_TENANT_WS_NAME} characters")
        name = body.name if c.org_id == DEV_ORG_ID else f"o{c.org_id[:8]}-{body.name}"
        try:
            org = org_mod.create_organization(name, body.archetype, body.size, body.seed)
        except SpecError as e:
            raise HTTPException(422, str(e))
        if c.org_id != DEV_ORG_ID:
            write_private(safe_child(data_root(), name) / tenancy.OWNER_FILE, c.org_id)
        return {"name": name, "kind": "organization", "org": org,
                "verification": verification.derive_organization(None)}

    @app.delete("/workspaces/{name}")
    def delete_workspace(name: str, c: CtxDep) -> dict[str, Any]:
        if name in list_packs():
            raise HTTPException(403, "packs ship with the platform and cannot be deleted")
        if is_tenant(name, c):
            # A folder with this bare name is somebody else's, never this workspace.
            raise HTTPException(404, "your own workspace is not deleted here; this deletes scenario orgs")
        try:
            org_mod.delete_organization(name)
        except FileNotFoundError:
            raise HTTPException(404, f"no organization named {name}")
        return {"deleted": name}

    @app.get("/workspaces/{name}/organization")
    def organization(name: str, c: CtxDep) -> dict[str, Any]:
        if is_tenant(name, c):
            raise HTTPException(404, "your own workspace has no generated organization; "
                                     "scenario orgs have one")
        try:
            return org_mod.read_org(name)
        except FileNotFoundError:
            raise HTTPException(404, f"{name} has no generated organization; packs ship "
                                     "their org inside the pack story")

    @app.get("/archetypes")
    def archetypes() -> list[dict[str, Any]]:
        return org_mod.archetypes()

    @app.get("/workspaces/{name}/discovery")
    def discovery(name: str, c: CtxDep) -> dict[str, Any]:
        pack = find_workspace(name, c)
        if pack is None:
            # Sketch 01: an empty class stays empty. A created org has no
            # migration artifacts to discover against, and this endpoint says
            # so instead of inventing findings or answering 404.
            try:
                org_mod.read_org(name)
            except FileNotFoundError:
                raise HTTPException(404, f"no workspace named {name}")
            return {"findings": [], "counts": {},
                    "note": "A created organization has no migration artifacts yet; "
                            "discovery reads merge logs, reconcile reports and checks, "
                            "none of which exist before a migration runs. Nothing is invented."}
        try:
            return discovery_mod.derive(pack)
        except duckdb.IOException as e:
            if not pack.is_tenant:
                raise
            raise HTTPException(409, RUN_HOLDS_STORE) from e

    @app.get("/workspaces/{name}/boards")
    def boards_list(name: str, c: CtxDep) -> list[dict[str, Any]]:
        return boards_mod.list_boards(workspace_pack(name, c))

    @app.get("/workspaces/{name}/boards/{slug}")
    def board_get(name: str, slug: str, c: CtxDep) -> dict[str, Any]:
        try:
            return boards_mod.read(workspace_pack(name, c), slug)
        except FileNotFoundError:
            raise HTTPException(404, f"no board {slug}")

    @app.put("/workspaces/{name}/boards/{slug}")
    def board_put(name: str, slug: str, body: BoardBody, c: CtxDep) -> dict[str, Any]:
        try:
            return boards_mod.write(workspace_pack(name, c), slug, body.model_dump())
        except boards_mod.BoardError as e:
            raise HTTPException(422, str(e))

    @app.delete("/workspaces/{name}/boards/{slug}")
    def board_delete(name: str, slug: str, c: CtxDep) -> dict[str, Any]:
        try:
            boards_mod.delete(workspace_pack(name, c), slug)
        except FileNotFoundError:
            raise HTTPException(404, f"no board {slug}")
        return {"deleted": slug}

    @app.post("/workspaces/{name}/boards/{slug}/run")
    def board_run(name: str, slug: str, c: CtxDep) -> dict[str, Any]:
        try:
            return boards_mod.run(workspace_pack(name, c), slug)
        except FileNotFoundError:
            raise HTTPException(404, f"no board {slug}")

    @app.get("/auth/status")
    def auth_status() -> dict[str, Any]:
        return {"seeded": auth_mod.seeded(), "dev_open": auth_mod.dev_open(),
                "signup": auth_mod.signup_mode(), "demo": visitor.demo_org() is not None,
                "note": "Every API route needs a session. Sign up to make an org, "
                        "or accept an invite to join one."}

    @app.post("/auth/demo")
    def auth_demo() -> dict[str, Any]:
        slug = visitor.demo_org()
        if slug is None:
            raise HTTPException(404, "this server has no demo org")
        return visitor.visit(slug, auth_mod._now())

    @app.post("/auth/signup", status_code=201)
    def auth_signup(body: SignupBody) -> dict[str, Any]:
        mode = auth_mod.signup_mode()
        if mode == "invite":
            raise HTTPException(403, "new orgs are by invite here. Ask an org owner for an invite, "
                                     "or try the demo.")
        if mode == "closed":
            raise HTTPException(403, "signups are closed here")
        try:
            return tenancy.signup(body.email, body.password, body.org_name, auth_mod._now())
        except tenancy.Invalid as e:
            raise HTTPException(422, str(e)) from e
        except tenancy.EmailTaken as e:
            raise HTTPException(409, "that email already has an account; sign in instead") from e

    @app.post("/auth/login")
    def auth_login(body: LoginBody) -> dict[str, Any]:
        try:
            return tenancy.login(body.email, body.password, auth_mod._now())
        except tenancy.BadCredentials as e:
            raise HTTPException(401, "that email and password do not match") from e

    @app.post("/auth/accept-invite")
    def auth_accept_invite(body: AcceptInviteBody) -> dict[str, Any]:
        if auth_mod.signup_mode() == "closed":
            raise HTTPException(403, "signups are closed here, invites included")
        try:
            return tenancy.accept_invite(body.token, body.password, auth_mod._now())
        except tenancy.NoSuchInvite as e:
            raise HTTPException(404, "that invite is not valid") from e
        except tenancy.BadCredentials as e:
            raise HTTPException(401, "that email and password do not match") from e
        except tenancy.Invalid as e:
            raise HTTPException(422, str(e)) from e

    @app.get("/auth/me")
    def auth_me(request: Request, c: CtxDep) -> dict[str, Any]:
        # A dev open server has no need of a token, but one it was handed still
        # has to be alive, or a client would never learn it logged out.
        token = auth_mod.bearer_token(request.headers)
        if token:
            c = auth_mod.session_ctx(token)
            if c is None:
                raise HTTPException(401, "no session", headers={"WWW-Authenticate": "Bearer"})
        return auth_mod.describe(c)

    @app.post("/auth/logout")
    def auth_logout(request: Request) -> dict[str, Any]:
        tenancy.revoke(auth_mod.bearer_token(request.headers))
        return {"ok": True}

    @app.post("/orgs/{slug}/switch")
    def org_switch(slug: str, c: CtxDep) -> dict[str, Any]:
        answer = tenancy.switch(c, slug, auth_mod._now())
        if answer is None:
            raise HTTPException(404, NOT_FOUND)
        return answer

    @app.post("/orgs/{slug}/invites", status_code=201)
    def org_invite(slug: str, body: InviteBody, c: CtxDep) -> dict[str, Any]:
        mine = tenancy.role_in(c.user_id, slug)
        if body.role in ROLES and not at_least(mine, body.role):
            raise HTTPException(403, "you cannot invite someone above your own role")
        quotas.check_seat(slug, body.email, auth_mod._now())
        try:
            return {"token": tenancy.invite(slug, body.email, body.role, auth_mod._now(), c.principal),
                    "email": body.email.strip().lower(), "role": body.role, "org_slug": slug}
        except tenancy.Invalid as e:
            raise HTTPException(422, str(e)) from e

    @app.get("/platform/map")
    def get_platform_map() -> dict[str, Any]:
        from .platform_map import platform_map
        return platform_map()

    @app.post("/workspaces/{name}/runs")
    def run(name: str, body: RunBody, response: Response, c: CtxDep) -> dict[str, Any]:
        return jobs_routes.submit_run(c, response, name, body.seed, body.stages, body.wait)

    @app.get("/workspaces/{name}/approvals")
    def approvals(name: str, c: CtxDep) -> list[dict[str, Any]]:
        pack = _serving_pack(name, c)
        with _ontology(pack) as ont:
            rows = _pending_approvals(ont)
            if pack.is_tenant:  # the approver sees what changes before deciding; this reads only
                rows = [{**r, "preview": actions_mod.preview(ont, r["action"], r["params"])} for r in rows]
            return rows

    @app.post("/workspaces/{name}/approvals/{seq}/decide")
    def decide(name: str, seq: int, body: DecideBody, c: CtxDep) -> dict[str, Any]:
        if body.decision not in ("approve", "deny"):
            raise HTTPException(422, "decision must be approve or deny")
        pack = _serving_pack(name, c)
        approver = c.principal if pack.is_tenant else body.approved_by
        if not approver:
            raise HTTPException(422, "approved_by: say who decides")
        if auth_mod.is_agent(approver) and not auth_mod.dev_open():
            raise HTTPException(422, "an agent cannot sign a decision")
        with _deciding(pack), _ontology(pack) as ont:
            row = next((p for p in _pending_approvals(ont) if p["seq"] == seq), None)
            if row is None:
                raise HTTPException(404, f"no pending approval with seq {seq}")
            if row["actor"] == approver:
                raise HTTPException(403, "you asked for this, so someone else decides it")
            context = {"role": _requester_role(c, row["actor"])} if pack.is_tenant else None
            if body.decision == "deny":
                ont.store.audit(actor=approver, on_behalf_of=row["actor"],
                                action=row["action"], status="denied",
                                params=row["params"], objects=[], before=None,
                                after=None, evidence=[], policy=None,
                                approved_by=approver, idempotency_key=None,
                                action_run=None)
                return {"status": "denied", "seq": seq}
            if row["action"] not in (ont.spec.get("actions") or {}):
                raise HTTPException(409, f"{row['action']} is no longer an action here, so it cannot run; deny it "
                                         "to clear the request")
            # A fresh idempotency key per approval row: the default key is
            # action+params, so approving a re-request would otherwise replay
            # the earlier run's cached result instead of executing.
            result = ont.act(row["action"], row["params"], actor=row["actor"],
                             approved_by=approver,
                             idempotency_key=f"approval-{seq}", context=context)
            return {"status": result.get("status"), "seq": seq, "result": result}

    @app.post("/workspaces/{name}/actions/{action}")
    def act(name: str, action: str, body: ActionBody,
            c: CtxDep) -> dict[str, Any]:
        actor = body.actor if auth_mod.dev_open() else c.principal
        pack = _serving_pack(name, c)
        if pack.is_tenant and action not in (pack.ontology.get("actions") or {}):
            raise HTTPException(404, f"no action named {action}; an owner or admin authors one first")
        with _ontology(pack) as ont:
            return ont.act(action, body.params, actor=actor,
                           # On a tenant workspace only the session says who is asking.
                           on_behalf_of=None if pack.is_tenant else body.on_behalf_of,
                           idempotency_key=_request_key(pack, actor, action, body),
                           context={"role": c.role} if pack.is_tenant else None)

    @app.get("/workspaces/{name}/audit/verify")
    def verify(name: str, c: CtxDep) -> dict[str, Any]:
        with _ontology(_serving_pack(name, c)) as ont:
            rows = ont.store.con.execute("select count(*) from audit_log").fetchone()[0]
            return {"intact": ont.store.verify_audit_chain(), "rows": rows}

    @app.get("/workspaces/{name}/audit")
    def audit(name: str, c: CtxDep, limit: int = 50) -> list[dict[str, Any]]:
        with _ontology(_serving_pack(name, c)) as ont:
            df = ont.store.con.execute(
                "select seq, ts, actor, on_behalf_of, action, status, approved_by, hash "
                "from audit_log order by seq desc limit ?", [limit]).fetchdf()
            return json.loads(df.to_json(orient="records"))

    @app.get("/workspaces/{name}/ontology")
    def ontology(name: str, c: CtxDep) -> dict[str, Any]:
        with _ontology(_serving_pack(name, c)) as ont:
            return {"describe": ont.describe(), "stats": ont.store.stats()}

    @app.get("/workspaces/{name}/objects/{type_}")
    def objects(name: str, type_: str, c: CtxDep,
                limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        with _ontology(_serving_pack(name, c)) as ont:
            return [ont.masked({**o, "_type": type_}, c.principal)
                    for o in ont.store.list(type_, limit, offset)]

    @app.get("/workspaces/{name}/objects/{type_}/{id_}")
    def obj(name: str, type_: str, id_: str,
            c: CtxDep) -> dict[str, Any]:
        with _ontology(_serving_pack(name, c)) as ont:
            o = ont.masked(ont.store.get(type_, id_), c.principal)
            if not o:
                raise HTTPException(404, f"no {type_} {id_}")
            xw = ont.store.con.execute(
                "select system, source_key, method, confidence from crosswalk where id = ?",
                [id_]).fetchall()
            return {**o,
                    "_crosswalk": [dict(zip(("system", "source_key", "method", "confidence"), r)) for r in xw],
                    "_neighbors": ont.store.neighbors(id_)}

    @app.get("/workspaces/{name}/objects/{type_}/{id_}/dashboard")
    def object_dashboard(name: str, type_: str, id_: str,
                         c: CtxDep) -> dict[str, Any]:
        """Sketch 02: the governed object page. Props, identity, history,
        the audit trail touching this object, pending approvals on it, and
        per-action permits from the real policy engine for the caller."""
        principal = c.principal
        pack = _serving_pack(name, c)
        with _ontology(pack) as ont:
            o = ont.masked(ont.store.get(type_, id_), principal)
            if not o:
                raise HTTPException(404, f"no {type_} {id_}")
            xw = ont.store.con.execute(
                "select system, source_key, method, confidence from crosswalk where id = ?",
                [id_]).fetchall()
            hist = ont.store.con.execute(
                "select version, changed_by, action_run, ts from object_history "
                "where id = ? order by version", [id_]).fetchall()
            trail = []
            for row in ont.store.con.execute(
                    "select seq, actor, on_behalf_of, action, status, approved_by, objects, params "
                    "from audit_log where objects like ? or params like ? order by seq desc limit 50",
                    [f"%{id_}%", f"%{id_}%"]).fetchall():
                objs = (json.loads(row[6]) if row[6] else []) or []
                params = (json.loads(row[7]) if row[7] else {}) or {}
                # A denial touches no object, so it carries the id only in its
                # params; the trail must show denials or governance is invisible.
                if (any(x.get("id") == id_ for x in objs if isinstance(x, dict))
                        or id_ in [str(v) for v in params.values()]):
                    trail.append(dict(zip(("seq", "actor", "on_behalf_of", "action",
                                           "status", "approved_by"), row[:6])))
            pending = [p for p in _pending_approvals(ont)
                       if id_ in json.dumps(p.get("params", {}))]
            # The live combined engine, dry-run against THIS object with a
            # clock, so an escalation grant scoped to this id shows as the
            # permit it is until it expires. Each action's env carries the id
            # under that action's own object-typed param name, the same shape
            # act() builds.
            engine = orgpolicy_mod.live_engine(name, pack=pack)
            now = _utcnow()
            allowed = []
            types = pack.ontology.get("object_types") or {}
            for action, adef in (pack.ontology.get("actions", {}) or {}).items():
                if pack.is_tenant:  # only the actions on this object's type, with the caller's role
                    if adef.get("object_type") != type_:
                        continue
                    pname = actions_mod.object_param(adef, types)
                    env = actions_mod.env_for(principal, c.role, {pname: id_})
                else:
                    pname = escalation_mod._object_param(name, "pack", action)
                    env = {"params": {pname: id_}, "principal": principal, "now": now}
                d = engine.authorize(principal, f"action:{action}", env)
                allowed.append({"action": action, "allowed": d.allowed, "reason": d.reason,
                                "requires_approval": bool(adef.get("requires_approval")),
                                "description": adef.get("description", ""), "param": pname,
                                "params": {p: v for p, v in (adef.get("params") or {}).items() if p != pname}})
            return {**o, "_crosswalk": [dict(zip(("system", "source_key", "method", "confidence"), r)) for r in xw],
                    "_neighbors": ont.store.neighbors(id_),
                    "_history": [dict(zip(("version", "changed_by", "action_run", "ts"), r)) for r in hist],
                    "_trail": trail, "_pending": pending, "_allowed_actions": allowed,
                    "_as": principal}

    @app.get("/workspaces/{name}/lake/tables")
    def lake_tables(name: str, c: CtxDep) -> list[dict[str, Any]]:
        lake = Lakehouse(workspace_pack(name, c))
        out = []
        for ident in lake.tables():
            layer, tname = ident.split(".")
            data = lake.read(ident)
            out.append({"ident": ident, "layer": layer, "name": tname,
                        "rows": data.num_rows, "columns": data.column_names})
        return out

    @app.post("/workspaces/{name}/lake/query")
    def lake_query(name: str, body: QueryBody, c: CtxDep) -> dict[str, Any]:
        sql = _guard_select_only(body.sql)
        limit = max(1, min(body.limit, sqlguard.MAX_ROWS))
        con = Lakehouse(workspace_pack(name, c)).connect(capped=True)
        try:
            try:
                cols, rows = sqlguard.run_capped(con, sql, limit)
            except Exception as e:  # a safe message and an id, not a 500
                raise HTTPException(400, sqlguard.safe_error(e)) from e
            return {"columns": cols, "rows": rows,
                    "truncated_at": limit if len(rows) == limit else None}
        finally:
            con.close()

    @app.get("/workspaces/{name}/reports/{report}")
    def reports(name: str, report: str, c: CtxDep) -> Any:
        if not re.fullmatch(r"[a-z_]+", report):
            raise HTTPException(422, "report names are lowercase words")
        path = workspace_pack(name, c).paths.reports / f"{report}.json"
        if not path.exists():
            raise HTTPException(404, f"no report {report}")
        return json.loads(path.read_text())

    @app.post("/workspaces/{name}/ask")
    def ask(name: str, body: AskBody,
            c: CtxDep) -> dict[str, Any]:
        pack = workspace_pack(name, c)
        llm = quotas.start_ask(c.org_id, auth_mod._now())
        log_path = _ask_log(pack, c)
        if log_path is not None:
            ensure_tenant(c.org_id)
        with _ask_ontology(pack, log_path) as ont:
            entry = ask_mod.ask(pack, ont, body.question, principal=c.principal, llm=llm, log_path=log_path)
            entry["verification"] = verification.derive(pack)
            if pack.is_tenant:  # rules pick the buttons from what was cited; the answer text is never read
                entry["offers"] = actions_mod.offers(actions_mod.servable(pack), ont.policy, entry,
                                                     c.principal, c.role)
            return entry

    @app.get("/workspaces/{name}/sources")
    def sources(name: str, c: CtxDep) -> list[dict[str, Any]]:
        """The connector registry, as declared: every legacy source with its
        system, format and layout. CDC and scheduled pulls are roadmap, and
        this endpoint does not pretend otherwise."""
        pack = workspace_pack(name, c)
        if pack.is_tenant:
            return [_source_view(s) for s in pack.spec["sources"]]
        return pack.spec.get("sources", [])

    @app.get("/workspaces/{name}/loads")
    def loads(name: str, c: CtxDep) -> dict[str, Any]:
        """Write-audit-publish, shown as it ran: every write with its audit
        branch, its checks, and whether it was published or quarantined."""
        pack = workspace_pack(name, c)
        path = pack.paths.reports / "migrate.json"
        if not path.exists():
            if pack.is_tenant:  # a new workspace has loaded nothing, and that is no error
                return {"run_id": None, "writes": [], "quarantine_tables": []}
            raise HTTPException(404, "no migrate report; run the pipeline first")
        report = json.loads(path.read_text())
        lake = Lakehouse(pack)
        report["quarantine_tables"] = lake.quarantine_tables()
        return report

    @app.get("/workspaces/{name}/governance")
    def governance(name: str, c: CtxDep) -> dict[str, Any]:
        pack = _serving_pack(name, c)
        actions = {
            a: {"requires_approval": bool(d.get("requires_approval")),
                "approver_roles": d.get("approver_roles", []),
                "description": d.get("description", "")}
            for a, d in (pack.ontology.get("actions", {}) or {}).items()
        }
        if pack.is_tenant:
            # Generated policy files by bare name across every org, so it is never read here.
            return {"rules": orgpolicy_mod.tenant_rules(pack), "generated_rules": [], "actions": actions,
                    "note": "Default deny. These rules are the only ones that decide on this workspace, "
                            "and the last one is the platform's: people can read. Your session sets "
                            "who you act as."}
        return {"rules": pack.policies.get("rules", []),
                "generated_rules": orgpolicy_mod.active_rules(name),
                "actions": actions,
                "note": "Default deny. Serving decisions combine the hand-written rules "
                        "with applied generated policy and unexpired escalation grants; "
                        "hand-written wins a conflict. Your session sets who you act as; "
                        "policy is a correctness control on this local build."}

    @app.post("/workspaces/{name}/governance/check")
    def governance_check(name: str, body: PolicyCheckBody, c: CtxDep) -> dict[str, Any]:
        pack = workspace_pack(name, c)
        env = {"now": _utcnow(), "principal": body.principal, **body.env}
        if pack.is_tenant:  # a tenant's permit reads the role, so use the one this org holds, not the body's
            env["role"] = _requester_role(c, body.principal)
        decision = orgpolicy_mod.live_engine(name, pack=pack).authorize(body.principal, body.action, env)
        return {"principal": body.principal, "action": body.action,
                "decision": decision.to_dict()}

    @app.get("/workspaces/{name}/principals")
    def principals(name: str, c: CtxDep) -> dict[str, Any]:
        pack = workspace_pack(name, c)
        rules = orgpolicy_mod.tenant_rules(pack) if pack.is_tenant else pack.policies.get("rules", [])
        from_rules = sorted({r.get("principal") for r in rules
                             if r.get("principal")})
        with _ontology(pack) as ont:
            from_audit = sorted({r[0] for r in ont.store.con.execute(
                "select distinct actor from audit_log").fetchall()})
        return {"policy_principals": from_rules, "seen_in_audit": from_audit,
                "note": "Principals are policy identities, not users. Dev open mode has no "
                        "authentication; you choose who you act as and the audit log records it."
                        if auth_mod.dev_open() else
                        "Principals are policy identities. Your session sets who you act as, "
                        "and the audit log records it."}

    @app.get("/workspaces/{name}/agents")
    def agents(name: str, c: CtxDep) -> dict[str, Any]:
        pack = workspace_pack(name, c)
        path = pack.paths.reports / "agents.json"
        if not path.exists():
            if pack.is_tenant:  # a tenant run has no agents stage (contract 3)
                return {}
            raise HTTPException(404, "no agents report; run the pipeline first")
        return json.loads(path.read_text())

    @app.get("/workspaces/{name}/traces")
    def traces(name: str, c: CtxDep) -> list[dict[str, Any]]:
        tdir = workspace_pack(name, c).paths.traces
        if not tdir.exists():
            return []
        out = []
        for f in sorted(tdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            out.append({"trace_id": f.stem, "spans": sum(1 for _ in f.open()),
                        "mtime": f.stat().st_mtime})
        return out[:200]

    @app.get("/workspaces/{name}/traces/{trace_id}")
    def trace(name: str, trace_id: str, c: CtxDep) -> list[dict[str, Any]]:
        if not re.fullmatch(r"[0-9a-f]+", trace_id):
            raise HTTPException(422, "trace ids are hex")
        path = workspace_pack(name, c).paths.traces / f"{trace_id}.jsonl"
        if not path.exists():
            raise HTTPException(404, f"no trace {trace_id}")
        spans = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        return sorted(spans, key=lambda s: s.get("start", 0))

    @app.get("/workspaces/{name}/ask/examples")
    def ask_examples(name: str,
                     c: CtxDep) -> list[dict[str, Any]]:
        pack = workspace_pack(name, c)
        with _ontology(pack) as ont:
            return ask_mod.examples(pack, ont, principal=c.principal)

    @app.get("/workspaces/{name}/ask/log")
    def ask_log(name: str, c: CtxDep) -> list[dict[str, Any]]:
        pack = workspace_pack(name, c)
        return ask_mod.read_log(pack, _ask_log(pack, c))

    @app.get("/workspaces/{name}/ask/metrics")
    def ask_metrics(name: str, c: CtxDep) -> dict[str, Any]:
        pack = workspace_pack(name, c)
        return ask_mod.metrics(pack, _ask_log(pack, c))

    @app.post("/workspaces/{name}/ask/replay")
    def ask_replay(name: str, body: ReplayBody, c: CtxDep) -> dict[str, Any]:
        pack = workspace_pack(name, c)
        log_path = _ask_log(pack, c)
        with _ask_ontology(pack, log_path) as ont:
            try:
                return ask_mod.replay(pack, ont, body.index, log_path)
            except IndexError as e:
                raise HTTPException(404, str(e))

    app.include_router(orgpolicy_mod.router)
    app.include_router(escalation_mod.router)
    app.include_router(asof_router)
    app.include_router(otel_router)
    app.include_router(training_mod.router)
    app.include_router(bi_router)
    app.include_router(engines_router)
    app.include_router(jobs_routes.router)
    app.include_router(ingest_router)
    app.include_router(ontology_router)
    app.include_router(settings_router)
    app.include_router(journey_routes.router)
    app.include_router(admin_router)

    # console/dist is built (make console) and gitignored, and the hosted image builds its
    # own. Absent, the API still serves, / says how to get it, and `ironwright platform`
    # says what to run.
    if CONSOLE_DIST.exists():
        # Next.js strips a trailing slash before it rewrites, so the page answers without one.
        @app.get("/console", include_in_schema=False)
        def console_no_slash(request: Request) -> HTMLResponse:
            return console_page(request.scope)

        app.mount("/console", ConsoleFiles(directory=CONSOLE_DIST, html=True), name="console")

        @app.get("/", include_in_schema=False)
        def home() -> RedirectResponse:
            return RedirectResponse("/console/")
    else:
        @app.get("/", include_in_schema=False)
        @app.get("/console", include_in_schema=False)
        def no_console() -> dict[str, str]:
            return {"console": "not built here. Run make console, then restart this server."}

    return app
