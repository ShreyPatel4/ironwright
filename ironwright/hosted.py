"""The platform app as a hosted server, behind `ironwright serve-platform`.

It carries S5's posture with one difference: the bind comes from the environment,
since a container has no one to type flags. The rule is the same two keys. An
address that is not loopback needs IRONWRIGHT_HOST and also
IRONWRIGHT_I_KNOW_THIS_IS_EXPOSED=1.

The health routes answer in an ASGI middleware, before the routes run, because a
load balancer has no session and the app's own gate is default deny. S5's hardening
sits outside them, so they still carry the security headers.
/healthz says the process is up. /readyz says the database and the object store
answer. A failed check is named and nothing else is said: no URL, no bucket, no
exception text, because those routes are public.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import auth, clientip, config
from .cli import _is_loopback

log = logging.getLogger("ironwright.hosted")
CHECK_TIMEOUT_SECONDS = 2
SERVER_ENVS = ("staging", "prod")


# Prod runs on a disk that is gone after a restart, so everything a tenant owns has to live
# somewhere else, and a session has to be signed with a key that outlives the process.
PROD_NEEDS = ("IRONWRIGHT_SECRET_KEY", "IRONWRIGHT_DB_URL", "IRONWRIGHT_STATE_URI", "IRONWRIGHT_LAKE_URI")


def check_posture() -> None:
    """DEV_OPEN turns the door off. That is for tests, never for a real deployment.
    Prod also refuses to boot on anything that would lose data or open the door wide."""
    env = config.setting("ENV", "local")
    if auth.dev_open() and env in SERVER_ENVS:
        raise SystemExit(f"refusing to start: IRONWRIGHT_DEV_OPEN=1 with IRONWRIGHT_ENV={env}")
    try:
        auth.signup_mode()
        clientip.header()
    except ValueError as e:
        raise SystemExit(f"refusing to start: {e}") from None
    if env != "prod":
        return
    missing = [name for name in PROD_NEEDS if not os.environ.get(name, "").strip()]
    if missing:
        raise SystemExit(f"refusing to start: IRONWRIGHT_ENV=prod needs {', '.join(missing)}")
    if not config.db_url().startswith("postgresql"):
        raise SystemExit("refusing to start: IRONWRIGHT_ENV=prod needs IRONWRIGHT_DB_URL to be Postgres")


def _check_db() -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    url = config.db_url()
    args: dict[str, Any] = {"connect_timeout": CHECK_TIMEOUT_SECONDS} if url.startswith("postgresql") else {}
    engine = create_engine(url, poolclass=NullPool, connect_args=args)
    try:
        with engine.connect() as con:
            con.execute(text("select 1"))
    finally:
        engine.dispose()


def _check_object_store() -> None:
    uri = config.lake_uri()
    if uri is None:
        if not os.access(config.data_root(), os.W_OK):
            raise OSError("data root is not writable")
        return
    from pyarrow import fs

    if object_store().get_file_info(_bucket(uri)).type != fs.FileType.Directory:
        raise OSError("bucket not found")


def _bucket(uri: str) -> str:
    return uri.removeprefix("s3://").split("/")[0]


def object_store(*, allow_bucket_creation: bool = False) -> Any:
    from pyarrow import fs

    props = config.s3_properties()
    return fs.S3FileSystem(access_key=props.get("s3.access-key-id"), secret_key=props.get("s3.secret-access-key"),
                           region=props["s3.region"], endpoint_override=props.get("s3.endpoint"),
                           connect_timeout=CHECK_TIMEOUT_SECONDS, request_timeout=CHECK_TIMEOUT_SECONDS,
                           retry_strategy=fs.AwsStandardS3RetryStrategy(max_attempts=1),
                           allow_bucket_creation=allow_bucket_creation)


def init_bucket(wait_seconds: float = 60) -> None:
    """Create the lake's bucket if it is missing, waiting for the store to come up.
    The compose init service runs this, so the stack needs no extra client image."""
    uri = config.lake_uri()
    if uri is None:
        return
    from pyarrow import fs

    bucket = _bucket(uri)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            store = object_store(allow_bucket_creation=True)
            if store.get_file_info(bucket).type != fs.FileType.Directory:
                store.create_dir(bucket)
            return
        except OSError as e:
            if time.monotonic() >= deadline:
                raise SystemExit(f"object store did not answer in {wait_seconds}s: {type(e).__name__}") from e
        time.sleep(1)


def readiness() -> dict[str, str]:
    checks = {}
    for name, check in (("db", _check_db), ("object_store", _check_object_store)):
        try:
            check()
            checks[name] = "ok"
        except Exception as e:  # noqa: BLE001  the type only: messages carry URLs and credentials
            log.warning("readiness check %s failed: %s", name, type(e).__name__)
            checks[name] = "failed"
    return checks


class HealthGate:
    """Answers /healthz and /readyz, passes everything else to the app untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path") if scope["type"] == "http" else None
        if path not in ("/healthz", "/readyz"):
            await self.app(scope, receive, send)
            return
        response = await self._answer(path, scope["method"])
        await response(scope, receive, send)

    @staticmethod
    async def _answer(path: str, method: str) -> JSONResponse:
        if method not in ("GET", "HEAD"):
            return JSONResponse({"detail": "method not allowed"}, status_code=405, headers={"Allow": "GET, HEAD"})
        if path == "/healthz":
            return JSONResponse({"status": "ok"})
        checks = await run_in_threadpool(readiness)
        ready = all(v == "ok" for v in checks.values())
        return JSONResponse({"status": "ready" if ready else "not_ready", "checks": checks},
                            status_code=200 if ready else 503)


def create_hosted_app() -> ASGIApp:
    from . import basepath
    from .api import harden
    from .platform_api import create_platform_app

    check_posture()
    config.secure_data_root()
    app = create_platform_app()
    app.add_middleware(HealthGate)
    # The prefix goes first of all, so every layer below sees the paths it sees at the root.
    return basepath.mount(harden(app))


def serve() -> None:
    import uvicorn

    host = config.bind_host()
    if not _is_loopback(host):
        if config.setting("I_KNOW_THIS_IS_EXPOSED") != "1":
            raise SystemExit(f"refusing to start: IRONWRIGHT_HOST={host!r} is not loopback; "
                             "this also needs IRONWRIGHT_I_KNOW_THIS_IS_EXPOSED=1")
        print(f"WARNING: exposed on {host}. Read docs/deploy-hosted.md first.", file=sys.stderr)
    # proxy_headers off, as in cli._serve: a peer must not pick its own address.
    uvicorn.run(create_hosted_app(), host=host, port=config.bind_port(), proxy_headers=False, server_header=False)
