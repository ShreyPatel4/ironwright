"""The demo of the hosted product, on Modal. One container, asleep when nobody is looking.

    modal deploy deploy/modal/app.py     # from the repo root
    modal app stop ironwright-demo       # turn it off

What it is: the same image as every other host, with the five demo packs baked in and the
demo door open. A visitor gets a viewer seat. Signups are closed. There is no database, no
bucket and no stored secret: accounts and sessions are in SQLite on the container's own disk,
which is thrown away when it stops, and the key that seals two-step secrets is made when it
wakes. A second container would not know the sessions of the first, so there is one. Nothing a visitor does outlives the visit,
and this is not where a customer's data could ever go. That needs deploy/cloudflare/.

Visitors come through one address, IRONWRIGHT_DEMO_ORIGIN, whose Worker forwards the path
unchanged. IRONWRIGHT_CLIENT_IP_HEADER stays unset on purpose: the modal.run address can be
reached directly, so a client address in a header could be made up. The sign-in limit is
therefore shared by everyone, and with signups closed there is no account to sign in to.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

import modal

PORT = 8000
ORIGIN = os.environ.get("IRONWRIGHT_DEMO_ORIGIN", "https://rebrand.coconutlabs.org")

SETTINGS = {
    "IRONWRIGHT_ENV": "staging",  # prod wants Postgres and a bucket, and this keeps neither
    "IRONWRIGHT_HOST": "0.0.0.0",
    "IRONWRIGHT_PORT": str(PORT),
    "IRONWRIGHT_I_KNOW_THIS_IS_EXPOSED": "1",
    "IRONWRIGHT_DATA": "/data",
    "IRONWRIGHT_BASE_PATH": "/projects/ironwright/app",
    "IRONWRIGHT_PUBLIC_URL": ORIGIN,
    "IRONWRIGHT_CONSOLE_ORIGIN": ORIGIN,
    "IRONWRIGHT_SIGNUP": "closed",  # outside prod the default is open
    "IRONWRIGHT_DEMO_ORG": "ironwright-demo",
    "IRONWRIGHT_SQL_MEMORY": "256MB",  # all visitors are one org, and three queries have to fit in 2 GiB
}

app = modal.App("ironwright-demo")

if modal.is_local():  # in the container this file is alone in /root, with no repo above it
    REPO = pathlib.Path(__file__).resolve().parents[2]
    image = (
        modal.Image.from_dockerfile(REPO / "Dockerfile", context_dir=REPO)
        .dockerfile_commands("USER root")
        .run_commands("IRONWRIGHT_DATA=/data ironwright run --pack all")
        .env(SETTINGS)
    )
else:
    image = modal.Image.debian_slim()


@app.function(
    image=image,
    cpu=(0.25, 1.0),  # reserved, most
    memory=(1024, 2048),
    min_containers=0,
    max_containers=1,
    scaledown_window=600,
)
@modal.concurrent(max_inputs=60)
@modal.web_server(PORT, startup_timeout=120)
def web() -> None:
    from cryptography.fernet import Fernet

    env = {**os.environ, "IRONWRIGHT_SECRET_KEY": Fernet.generate_key().decode()}
    subprocess.Popen(["ironwright", "serve-platform"], env=env, cwd="/data")
