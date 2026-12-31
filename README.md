# Ironwright

I built Ironwright to show one thing end to end: how you take a company that runs on old systems
(mainframe files, aging databases, CSV drops) and get it to a point where AI agents can make real
business decisions on top of it, safely.

![A recorded run of ironwright demo. A made-up bank's old files are loaded, compared with the old reports and joined. The agent wants to close an alert, policy refuses, it recommends closing instead, a simulated person approves, and the old system takes the write.](media/demo.svg)

That is a real run at its real speed, on a 4 core Linux machine. `python scripts/record_first_run.py` records it again.

## Try it

You need [uv](https://docs.astral.sh/uv/) and git. No clone, no Docker, no API key, no account:

```bash
uvx --from git+https://github.com/ShreyPatel4/ironwright ironwright demo
```

In a clean container with 4 cores and nothing but uv and git, that took 33 seconds, downloads included. It writes
one folder, `data/`, where you run it, and about 700 MB of packages in uv's cache (`uv cache clean` empties it).
`uvx` does not keep the command, so the demo ends with the full lines to paste next. To type only `ironwright`
from then on: `uv tool install git+https://github.com/ShreyPatel4/ironwright`.

Nothing to install at all: [click through a recorded run](https://www.coconutlabs.org/projects/ironwright/demo)
in your browser.

## The five companies

It's not one demo. It's one engine and five mock businesses, each with its own legacy mess,
its own ontology and its own agent:

| Pack | Company | The decision the agent takes on |
|---|---|---|
| `retail` | Brightline Retail | Why is this item underperforming in this store, and what do we do? |
| `supply_chain` | Corvane Distribution | This shipment is late. Why, and expedite, reroute or just tell the customer? |
| `banking_aml` | Harborview Bank | Is this AML alert worth escalating, or can it be recommended for closure? |
| `insurance_claims` | Granite Mutual | Fast track this claim, send it to coverage review, or refer it to SIU? |
| `insurance_policy` | Quillback Casualty | Was this loss covered on the loss date, or does a person need to review the coverage? |

There is also a team version, not deployed anywhere yet. You can run it yourself. A team signs up, uploads exports from their old systems, and gets
the same gated pipeline over their own files. A second org on the same server gets a 404 on all of it.

## Your own files, from a fresh clone

You need uv and node:

```bash
git clone https://github.com/ShreyPatel4/ironwright && cd ironwright
uv sync
(cd console && npm ci && npm run build)   # dist/ is not in git, so a clone has no console until now

uv run ironwright platform                # terminal 1: API and console on http://127.0.0.1:8000/console/
uv run ironwright worker                  # terminal 2: runs the profile, run and ontology jobs
```

`ironwright platform` warns loudly when the console build is missing or older than `console/src`,
and serves anyway.

Open http://127.0.0.1:8000/console/ and press Sign up. That makes your org and you are its owner.
There is no account to seed. The wizard then takes you through upload, profile, map, run and ontology
to a grounded answer in Ask.

No export at hand? Upload the two small files in `tests/fixtures/ingest/join/`, `customers.csv` and `orders.csv`.
To read the five companies in the console too, run `uv run ironwright run --pack all` once in the same folder.

When the next export arrives, open Sources. Upload a new version and I show you what changed. A change
that would break the run stops it, and Ask keeps serving the last good data until you update the spec
or upload a corrected file. Add another dataset to the same workspace from the same screen.

If a key column was only renamed, upload a corrected file. Updating the spec clears the block, but your
silver models keep selecting the old name, so that column reads null from then on. The screen warns you.

```mermaid
flowchart LR
  U["Upload new version"] --> D{"Drift report"}
  D -- "info or warn" --> R["Run"]
  D -- "block" --> F["Update the spec,<br/>or upload a corrected file"]
  F --> D
  R --> L["Last good data replaced<br/>only if the checks pass"]
```

## The stack in one picture

```mermaid
flowchart LR
  subgraph RAW["1. Raw / legacy"]
    MF["Mainframe fixed width"]
    DB["Old SQLite apps"]
    CSV["CSV drops"]
    EV["Event JSONL"]
  end
  subgraph LAKE["2. Logic layer: Iceberg lakehouse"]
    B["Bronze<br/>strings, run id"] --> S["Silver<br/>typed, deduped"] --> G["Gold<br/>business metrics"]
    WAP{{"Write Audit Publish<br/>branch, check, fast-forward"}}
  end
  subgraph ONT["3. Ontology"]
    ER["Identity resolution<br/>crosswalk + provenance"]
    OBJ["Objects and links"]
    FN["Functions (reads)"]
    ACT["Actions (writes)"]
  end
  subgraph APP["4. Application"]
    AG["LangGraph agent"]
    HUM["Human approval"]
    API["REST API"]
    MCP["MCP server"]
  end
  RAW --> B
  G --> ER --> OBJ
  OBJ --> FN & ACT
  FN --> AG --> ACT
  ACT -- "needs approval" --> HUM --> ACT
  ACT -- "outbox" --> RAW
  API & MCP --> FN & ACT
  POL["Cedar-style policy<br/>default deny"] -.-> ACT & FN
  AUD["Hash-chained audit"] -.-> ACT
  OTEL["OTel-shaped traces"] -.-> AG
  EVAL["Evals at every layer"] -.-> LAKE & ONT & AG
```

## What happens when you run it

```mermaid
sequenceDiagram
  participant Gen as Generator
  participant Lake as Lakehouse
  participant Rec as Reconcile
  participant Ont as Ontology
  participant Agent
  participant Human
  participant Legacy
  Gen->>Gen: write legacy files with planted problems + ground truth
  Gen->>Lake: migrate: bronze, silver, gold (each write goes through WAP)
  Lake->>Rec: compare to the legacy report: matched, explained or unexplained
  Lake->>Ont: resolve identities, build objects and links
  Agent->>Ont: call functions (policy checked, evidence ids returned)
  Agent->>Agent: rules diagnose, LLM narrates with [ev:id] citations
  Agent->>Ont: propose action (policy, params, preconditions)
  Ont-->>Agent: needs approval
  Agent->>Human: interrupt (checkpointed)
  Human->>Agent: approve (new trace, linked to the first)
  Agent->>Ont: execute, audit, outbox
  Ont->>Legacy: write back (retry, reject, compensate)
```

## Run the demo companies

From a clone, with Python 3.10 to 3.14:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

ironwright demo --pack retail      # one company in plain words
ironwright run --pack all          # all five, every check: generate, migrate, reconcile, ontology, agents, evals, export
ironwright trace --pack retail     # the nested span tree of one agent run
make demo                         # run all five, then serve the web demo on http://localhost:8001
ironwright serve --pack banking_aml   # REST API on :8000 (try the X-Principal header)
ironwright mcp --pack retail          # MCP server: tools are generated from ontology.yaml
pytest -q                         # every pack must pass every eval layer
```

`ironwright serve` and `ironwright platform` bind 127.0.0.1. Anything else needs `--host` plus
`--i-know-this-is-exposed`. `IRONWRIGHT_KILL_SWITCH=1` turns off Ask and actions and leaves reads up.
`ironwright platform` needs a sign-in, and anyone can sign up. `ironwright serve` still trusts `X-Principal`, so keep it on loopback. What I protect, from whom, and
the test behind each control: [docs/threat-model.md](docs/threat-model.md).

Each stage also runs on its own: `ironwright generate|migrate|reconcile|ontology|agents|evals|export --pack <name>`.

### Using a real LLM (optional)

The default is `offline`: a template narrator, so runs are free and deterministic. The agent's
decisions come from rules either way. The model only writes the explanation, and a guardrail
rewrites any narration that cites evidence the agent never gathered.

```bash
IRONWRIGHT_LLM=ollama ironwright agents --pack retail                 # free, local
IRONWRIGHT_LLM=cloudflare CF_ACCOUNT_ID=... CF_API_TOKEN=... ironwright agents --pack retail   # Workers AI free tier
IRONWRIGHT_LLM=anthropic ANTHROPIC_API_KEY=... ironwright agents --pack retail
```

## What each layer promises, and how it is checked

| Layer | Promise | Eval |
|---|---|---|
| Pipeline | Nothing that failed a blocking check reaches main | no blocking failures published, quarantine counts match what was planted |
| Migration | The new platform matches legacy, or the difference is explained | `cutover_ready` only when zero unexplained differences |
| Ontology | One real thing is one object | pairwise precision and recall vs ground truth, orphan links |
| Actions | Writes are safe | replay is a no-op, unknown principal denied, bad params blocked, no approval means no write, forbidden denied, audit chain intact |
| Agents | Decisions are right and grounded | accuracy and confusion matrix vs planted truth, groundedness, policy violations, latency |

Ground truth comes from the generator, which knows exactly which problems it planted.

## Repo map

```
ironwright/
  legacy.py        read fixed width, csv, sqlite, jsonl as strings
  lake.py          PyIceberg catalog, Write Audit Publish, quarantine
  quality.py       structural and semantic checks with severity and owner
  reconcile.py     legacy report vs lake, with known differences
  ontology/        build (identity resolution), store (DuckDB), runtime (functions, actions, outbox)
  policy.py        Cedar-style permit/forbid with conditions
  agents/graph.py  LangGraph: intake, gather, diagnose, narrate, propose, approval, execute
  tracing.py       nested spans, events, links, PII redaction
  evals.py         the five eval layers
  api.py, mcp_server.py, export.py, cli.py
  packs/<pack>/    pack.yaml, generator.py, models/{silver,gold}/*.sql, ontology.yaml, policies.yaml, usecases.yaml
web/               static demo (vanilla JS) that reads web/data/<pack>.json
deploy/            Cloudflare Pages + Worker, free-tier and AWS notes
docs/              architecture, interview walkthrough, build log
```

Adding another company means adding a folder under `packs/`. The engine does not change.

## Cost plan

1. **Local**: everything above, $0.
2. **Free tiers**: Cloudflare Pages for the demo, Workers AI for narration, R2 for the Iceberg warehouse, D1 for the audit log. See [deploy/README.md](deploy/README.md).
3. **coconutlabs.org on Cloudflare**: the same Pages project on a custom subdomain, plus a small Worker for live agent runs.
4. **AWS mapping** (how this would run at a client): S3 Tables, Glue, Aurora, Bedrock AgentCore. Each pack lists its own mapping in `pack.yaml`.

## Docs

- [Architecture](docs/architecture.md): every layer, with diagrams
- [Interview walkthrough](docs/interview-walkthrough.md): how I'd present this in 5 and 20 minutes
- [Build log](docs/build-log.md): bugs the evals caught while I built it
- [Roadmap](docs/ROADMAP.md): the scenario engine, platform console, staging, live, and the security model
- [Claude Code kickoff prompts](docs/claude-code-kickoff.md): one prompt per phase
- Use-case films: `python scripts/film_specs.py && python scripts/build_films.py --video` renders one film per use case into `dist/films/`, using each pack's real export
- Intro video: `python scripts/build_intro.py --video` renders `dist/ironwright-intro.mp4` from `web/intro/`

All companies, people and numbers are fictional and generated. MIT licensed.
