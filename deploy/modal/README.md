# The read-only demo on Modal

The hosted server with the door set to visitors: `/auth/demo` gives anyone a viewer seat, signups
are closed, and the five demo companies are baked into the image. One container, asleep after ten
minutes with nobody there. It keeps nothing: no database, no bucket, no stored secret. Anything
that has to last belongs on `deploy/cloudflare/`.

```bash
modal deploy deploy/modal/app.py      # from the repo root, prints the address
modal app logs ironwright-demo
modal app stop ironwright-demo        # off
```

Visitors use a page address, not the modal.run one. Whatever serves it forwards
`/projects/ironwright/app/*` there with the path unchanged, and `IRONWRIGHT_DEMO_ORIGIN` at deploy
time names its origin (default `https://rebrand.coconutlabs.org`).

Check it from outside. On macOS a python.org Python has no certificates of its own, so point
`SSL_CERT_FILE` at certifi's first, or the script says "not ready" about a server that is up:

```bash
python deploy/hosted_smoke.py --base https://rebrand.coconutlabs.org --base-path /projects/ironwright/app --wait 60
```

| Measured 31 December 2026 | |
|---|---|
| Image build | 96 s |
| First answer from asleep | 7.3 s, one try |
| Reserved, most | 0.25 core and 1 GiB, 1 core and 2 GiB |

What it does not do: a viewer cannot ask, run, upload or approve. Everyone shares one sign-in limit,
because the modal.run address can be reached directly and a client address in a header could be made
up. With signups closed there is no account to sign in to, so that limit only covers the demo door. It is ten new visitors a
minute for everyone together, so one person can keep the door shut. A sleep, a restart or a new
deploy signs everyone out, and they come in by the door again.
