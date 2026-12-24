# Ironwright on Cloudflare Containers

This is how I put the hosted product at `coconutlabs.org/projects/ironwright/app/`.

```mermaid
flowchart LR
  B["Browser<br/>coconutlabs.org/projects/ironwright/app/..."] --> V["Vercel<br/>next.config.ts rewrite"]
  V -- "same path" --> W["Worker ironwright-platform<br/>shrey77-wrk.workers.dev<br/>security headers, starting page"]
  W -- "getByName(main)" --> C["Container, one instance<br/>ironwright serve-platform<br/>+ ironwright worker"]
  C -- "TLS" --> N[("Neon Postgres<br/>tenancy, jobs,<br/>Iceberg catalog")]
  C -- "S3 API" --> R[("R2 ironwright-state<br/>lake + durable state")]
```

The coconutlabs.org zone is DNS only and Vercel serves the site, so a Worker route would never
fire. The site rewrites the path to the Worker on workers.dev instead, the same way `/live` works.
The path arrives at the container unchanged, and `IRONWRIGHT_BASE_PATH` lets the app answer it.
The same container also answers at the root of the workers.dev host, which is handy for smoke tests.

One instance runs the API and the job worker together, because they share the data root. The
container disk is wiped on sleep or restart, so C1's durable state (`IRONWRIGHT_STATE_URI`) keeps
tenant files on R2, Neon keeps the metadata, and the demo packs are rebuilt from code at boot.
The container sleeps after an hour idle. The next visitor sees a calm "starting up" page that
checks again every few seconds, until the demo packs are built. That took 40 seconds on four fast
cores with a local lake, so expect longer here. A build that has not finished after four minutes is
stopped, and the product opens without the packs it did not reach. Time the first deploy before
linking to it: if the build needs more than that here, retail and supply_chain never appear.

## The checklist, in order

Everything below runs from `deploy/cloudflare/` on my laptop. Nothing here is automated, on purpose.

1. **Log in.** `npm install`, then `npx wrangler login`, then `npx wrangler whoami`. Note the account id.
2. **Workers Paid.** Containers need it. Dashboard, Workers and Pages, Plans. Check with
   `npx wrangler containers list` (it errors on the free plan).
3. **Neon.** Create a project `ironwright` in a US East region. Copy the pooled connection string.
   It looks like `postgresql://USER:PASSWORD@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require`.
   The container connects to it directly over TLS. Hyperdrive only helps Worker code, so I skip it.
4. **R2.** `npx wrangler r2 bucket create ironwright-state`. Then R2, Manage API tokens, create an
   Object Read and Write token scoped to `ironwright-state`. Keep the access key id, the secret and
   the S3 endpoint `https://<account_id>.r2.cloudflarestorage.com`.
5. **Secrets.** Each one prompts for the value, so nothing lands in shell history:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # the key below
   npx wrangler secret put IRONWRIGHT_SECRET_KEY
   npx wrangler secret put IRONWRIGHT_DB_URL
   npx wrangler secret put IRONWRIGHT_S3_ENDPOINT
   npx wrangler secret put AWS_ACCESS_KEY_ID
   npx wrangler secret put AWS_SECRET_ACCESS_KEY
   npx wrangler secret put IRONWRIGHT_METRICS_TOKEN
   ```

   `ANTHROPIC_API_KEY` is optional, and it does nothing until `IRONWRIGHT_LLM` is `anthropic` in
   `wrangler.jsonc`. Without both the narration stays offline and answers still cite evidence.
   Plain settings (prod, the prefix, invite only signups, the demo org, the bucket URIs) are in
   `wrangler.jsonc` under `vars`. A prod container refuses to boot without the secret key, the
   database, the state URI and the lake URI.
6. **Deploy.** `npm test && npx wrangler deploy`. The first deploy builds the repo `Dockerfile` and
   pushes it, which takes a few minutes. The output names the URL,
   `https://ironwright-platform.shrey77-wrk.workers.dev`.
7. **The first account.** Nobody can sign up in invite mode, so the first login is made by hand, from
   the repo root, with the same Neon string: `IRONWRIGHT_DB_URL=... ironwright auth-set`. It asks for an
   email and a password. I have not run this against Neon. This login is the operator's: it owns the
   dev org, which has no quotas and can write to the demo packs. Never invite a customer from it. There
   is no way yet to make a customer's own org while signups are by invite. That is still to be built.
8. **The site.** Apply `coconutlabs-site.patch` in the coconutlabs-site checkout
   (`git apply --check` first), run its gates (`npm run test:all`), and push it the way that repo
   ships. That adds the two rewrites and the "Try it" link.

## Smoke

The first request wakes the container, so I give it a few minutes:

```bash
python deploy/hosted_smoke.py --base https://ironwright-platform.shrey77-wrk.workers.dev \
    --base-path /projects/ironwright/app --wait 300
python deploy/hosted_smoke.py --base https://coconutlabs.org --base-path /projects/ironwright/app --wait 300
```

Signups are invite only in prod, so the smoke walks what a visitor can do: health, the console
page, the door closed, signup refused, the demo door opening a viewer seat that reads a demo pack
and cannot write. The full tenant walk runs locally with `make cf-check`, and the GitHub workflow
`deploy-cloudflare.yml` runs both the deploy and this smoke when I start it by hand.

## Stop it in a hurry

Set `IRONWRIGHT_KILL_SWITCH` to `1` under `vars` in `wrangler.jsonc` and deploy. Writes are then
refused and reads go on. The container reads it when it starts, so check that it restarted.

## Rollback

```bash
npx wrangler deployments list
npx wrangler rollback <deployment-id>
```

Check which image the container runs after a rollback (`npx wrangler containers list`). I have not
confirmed that a rollback moves the image back with the Worker. If it does not, check out the older
commit and deploy that. Neon and R2 are untouched by
it, so data written since stays. If a schema change is the problem, Neon's branch restore takes
the database back to a point in time. To take the product down entirely, remove the two rewrites
from the site (the marketing page stays), or `npx wrangler delete ironwright-platform`.

## Limits I know about

| Limit | Why |
|---|---|
| One instance | Two would split the data root. RPO is the last completed operation (C1). |
| Cold start of a minute or more | The image boots and the demo packs rebuild before anything is served. A read during the build would break it. Not timed on Cloudflare yet. |
| Door rate limits are still shared through coconutlabs.org | The Worker tells the app each client's address, so on workers.dev every visitor has their own ten tries a minute. Through the site the Worker sees Vercel. It takes the visitor's address from `x-vercel-forwarded-for` only when the request also carries `x-ironwright-site-key`, the same value as the Worker secret `IRONWRIGHT_SITE_KEY`. The site does not send that key yet, a rewrite in `next.config.ts` cannot add a header, and I have not seen on a real request that Vercel passes the address on. Until both are done, visitors who reach us through one Vercel address share its ten tries, the demo door included. The lock per email does not depend on any of this. |
| No mail provider | Mail goes to a file in the container, which is gone after a sleep, so a password reset or a verify link reaches nobody. An invite still works: the console shows the admin the link. To send mail, set `IRONWRIGHT_MAIL` to `resend` and `IRONWRIGHT_MAIL_FROM` under `vars`, and `IRONWRIGHT_MAIL_KEY` with `npx wrangler secret put`. |
