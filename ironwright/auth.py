"""Request identity: from a session cookie or a bearer token to a Ctx, through the tenancy store.

A browser carries the httpOnly session cookie and must send X-CSRF-Token on every
unsafe request. An API client sends Authorization: Bearer and needs no CSRF token,
because nothing ambient carries it. An Authorization header never falls back to the cookie.

ctx() is the one FastAPI dependency that says who is calling and for which org.
The principal is user:<user_id> and comes from the session and nowhere else. An
agent principal can never come from a request, because no user id starts that way.

IRONWRIGHT_DEV_OPEN=1 keeps the old open behavior for tests and demo-check: no
token needed, a fixed dev org, and the X-Principal header names the caller.
Seeding a local operator happens through `ironwright auth-set <email>`, which
prompts for the password so no secret ever lands in code, logs or history.
"""
from __future__ import annotations

import os
import time
from typing import Any

from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from . import durable
from .config import setting
from .security import cookies, tokens
from .tenancy import service
from .tenancy.models import DEV_ORG_ID, DEV_ORG_SLUG, DEV_USER_ID, Ctx

CONSOLE_PRINCIPAL = "user:console"
IDLE_SECONDS = service.IDLE_SECONDS
# "/" only redirects to the console, and "/console" is the console page without its
# slash. The console itself is a mount, which route dependencies never reach.
PUBLIC_ROUTES = frozenset({"/auth/status", "/auth/login", "/auth/signup",
                           "/auth/accept-invite", "/auth/demo", "/auth/verify", "/auth/reset-request",
                           "/auth/reset", "/auth/mfa", "/auth/logout", "/", "/console"})
SIGNUP_MODES = ("open", "invite", "closed")
SESSION_COOKIE = cookies.SESSION_COOKIE
# All a member can reach while their org requires MFA and they have not set it up.
MFA_SETUP_ROUTES = frozenset({"/auth/me", "/auth/logout", "/auth/mfa/status", "/auth/mfa/enrol",
                              "/auth/mfa/confirm", "/auth/sessions", "/auth/sessions/{session_id}",
                              "/auth/sessions/revoke-all", "/orgs/{slug}/switch"})
MFA_FIRST = "your org requires two-step sign in. Set it up in Settings, Security"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_now = time.time


def dev_open() -> bool:
    return os.environ.get("IRONWRIGHT_DEV_OPEN") == "1"


def signup_mode() -> str:
    """IRONWRIGHT_SIGNUP: open makes orgs, invite lets only the invited in, closed lets
    nobody new in. Signing in always works. Prod defaults to invite, everything else to open."""
    raw = (setting("SIGNUP") or "").strip().lower()
    if not raw:
        return "invite" if setting("ENV", "local") == "prod" else "open"
    if raw not in SIGNUP_MODES:
        raise ValueError(f"IRONWRIGHT_SIGNUP must be one of {', '.join(SIGNUP_MODES)}, not {raw!r}")
    return raw


def is_agent(principal: str) -> bool:
    return principal.strip().lower().startswith("agent:")


def set_account(email: str, password: str) -> None:
    try:
        service.seed_operator(email, password, _now())
    except service.Invalid as e:
        raise ValueError(str(e)) from e


def seeded() -> bool:
    return service.any_users()


def bearer_token(headers: Headers) -> str:
    """The request's session token: the bearer, or the cookie when no Authorization
    header was sent. Middleware that only needs to know the org reads this."""
    return cookies.credential(headers)[0]


def session_ctx(token: str) -> Ctx | None:
    """A session or an org API token. Middleware that only needs the org reads this."""
    if tokens.is_token(token):
        got = tokens.resolve(token, _now())
        return got[0] if got else None
    return service.resolve(token, _now())


def is_service(principal: str) -> bool:
    return principal.startswith("service:")


def _dev_ctx(request: Request) -> Ctx:
    return Ctx(org_id=DEV_ORG_ID, org_slug=DEV_ORG_SLUG, user_id=DEV_USER_ID, role="owner",
               principal=request.headers.get("x-principal", CONSOLE_PRINCIPAL))


def ctx(request: Request) -> Ctx:
    """Who is calling, and for which org. The one dependency; see contract 1."""
    if dev_open():
        found = _dev_ctx(request)
        durable.hydrate_for(request, found.org_id)
        return found
    token, via = cookies.credential(request.headers)
    template = getattr(request.scope.get("route"), "path", None)
    if via == "bearer" and tokens.is_token(token):
        got = tokens.resolve(token, _now())
        if got is None:
            raise HTTPException(401, "no session", headers={"WWW-Authenticate": "Bearer"})
        found, scopes = got
        if not tokens.allows(scopes, request.method, template):
            raise HTTPException(403, tokens.REFUSAL)
        request.state.ctx = found
        durable.hydrate_for(request, found.org_id)
        return found
    found = getattr(request.state, "ctx", None) if via else None
    found = found if found and not is_service(found.principal) else session_ctx(token)
    if found is None or is_service(found.principal):
        raise HTTPException(401, "no session", headers={"WWW-Authenticate": "Bearer"})
    if via == "cookie" and request.method not in SAFE_METHODS \
            and not cookies.csrf_ok(token, request.headers.get(cookies.CSRF_HEADER)):
        raise HTTPException(403, "this request needs the X-CSRF-Token header; reload the page and try again")
    if template not in MFA_SETUP_ROUTES and service.mfa_setup_required(found):
        raise HTTPException(403, MFA_FIRST)
    request.state.ctx = found
    # An account route reads no tenant file. If one org's snapshot cannot be read, its people
    # still have to be able to sign out, switch to an org that works, or delete the broken one.
    if template and (template.startswith("/auth/") or template in ("/orgs/{slug}/switch", "/orgs/{slug}/delete")):
        return found
    durable.hydrate_for(request, found.org_id)  # a fresh disk gets this org back first
    return found


def describe(found: Ctx) -> dict[str, Any]:
    if found.org_id == DEV_ORG_ID and found.user_id == DEV_USER_ID:
        return {**found.__dict__, "email": None, "orgs": []}
    return service.describe(found)


class BindPrincipalHeader:
    """Makes X-Principal the session's principal, whatever the client sent.

    Only asof.py still reads the header. This stops that route trusting the
    client until it moves to ctx(), then this class can go.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not dev_open():
            headers = [h for h in scope["headers"] if h[0] != b"x-principal"]
            found = session_ctx(bearer_token(Headers(scope=scope)))
            state = dict(scope.get("state") or {})
            if found:
                headers.append((b"x-principal", found.principal.encode()))
                state["ctx"] = found
            scope = {**scope, "headers": headers, "state": state}
        await self.app(scope, receive, send)
