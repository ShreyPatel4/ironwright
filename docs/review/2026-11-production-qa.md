# Production QA, November 2026 (Q1)

I ran the stack that is about to ship as a strict buyer's QA lead would, on 2026-11-06 and 07. This page lists what broke, what held, and whether I would launch.

## What I tested

The ticket said to merge `saas/g2-tenant-views` and `saas/g6-tenant-actions` onto main. Neither merges cleanly onto `origin/main` at `5cd4d82`, because both were cut before #43 (G3) landed. Main plus G2 alone conflicts too, so the ticket's fallback did not apply. I resolved the textual conflicts keep-both, in a local branch I never pushed:

| Step | What | Result |
|---|---|---|
| 1 | `origin/main` `5cd4d82` + G2 `a7c8691`, conflicts in `ci.yml`, `BIEmbed.jsx`, `build-log.md`, `platform_api.py` (ask log routes kept main's per-org log) | merged |
| 2 | + G6 `2afa101`, conflicts in `platform_api.py` (imports, `WRITE_ROLES`, governed routes take G6's `_serving_pack`), `build-log.md` | merged, **but 500s** (QA-01) |
| 3 | Two local fixes so I could keep testing: restore `workspaces_tenant as wt`, and point main's three `_ask_pack` calls at G2's `workspace_pack` | `pytest -q`: **2253 passed, 1 failed** (QA-02), 610 skipped |

The second fix in step 3 was my own merge mistake, so it is not a finding. Everything below ran on that integration unless a row says main.

- **Stack.** `ironwright platform --port 8020` and `ironwright worker`, SQLite, local disk, `IRONWRIGHT_DATA` in a scratch dir, `IRONWRIGHT_DEV_OPEN` unset. Console built with `npm run build` from the integration. To prove QA-03 is on main and not only on the integration, I ran pure main once on a spare port.
- **Browser.** Headless Chromium through Playwright, at 1440x900 and 390x844, with axe-core 4.10.2 on every desktop view.
- **Walk.** `tests/qa/test_production_walk.py` is in this PR. It skips in plain `pytest -q`, and its docstring says how to re-run it. Its raw log is `docs/review/qa-2026-11/walk.json`. That log also names shots I pruned from the PR, which were views with no finding.
- **Not covered.** Compose, Postgres, the S3 lake and the Cloudflare route. Item 9 keyboard covered the sign-up door only, not every wizard step. The click-everything pass skips buttons that delete, deny, approve, export or sign out, and it misses buttons that re-render while it walks.

```mermaid
flowchart LR
  M["origin/main 5cd4d82"] --> I["local integration<br/>+ G2 + G6, keep-both"]
  I --> S["platform :8020<br/>+ worker"]
  S --> A["API probes<br/>signup, uploads, roles,<br/>81-route isolation sweep"]
  S --> W["Playwright walk<br/>3 orgs, every view x 2 widths,<br/>sessions, roles, axe"]
  A --> R["this report"]
  W --> R
```

## Findings

Severity: P0 blocks launch, P1 must fix before launch, P2 polish, P3 nice. Each P0 and P1 has its own issue, labeled `qa` (#51 to #56). P2 and P3 are one checklist, #57. Shots live under `docs/review/qa-2026-11/shots/`. "API" means the evidence is the request itself, written in the steps.

| ID | Sev | Area | Steps to reproduce | Expected | Actual | Shot | Owner |
|---|---|---|---|---|---|---|---|
| QA-01 #51 | P0 | Governed actions on a tenant workspace (integration) | Merge G2 and G6 onto main keep-both. Sign up, finish the wizard, then `GET /workspaces/<ws>/objects/<Type>` | 200 | 500 `internal error` with a request id. Server log: `NameError: wt` in `_serving_pack`. G2 moved `workspaces_tenant as wt` out of `platform_api.py`, and G6's new resolver still calls `wt.`. Objects, audit, approvals, decide, act and ontology all 500 on every tenant workspace. The journey's `govern_action` step goes red. `ruff --select F821` catches it | API (repro in steps) | api |
| QA-02 #52 | P1 | Approvals on a tenant workspace (integration) | Same merge. A member asks for an accepted action, then the owner opens the workspace | An Approvals view to decide it | The rail hides Approvals: G2 added `TENANT_HIDDEN = {agents, training, approvals}` and G6 needs the view. A member's request can never be approved in the UI. `tests/test_console_actions.py` fails on the integration and passes on G6 alone | `v-qa-desk-Pipeline.png` (rail note) | console |
| QA-03 #53 | P1 | Reads under concurrency (**on main**) | Any workspace, 12 parallel `GET`s over `ontology`, `approvals`, `audit`, `training/labels` | 200 for all | Main: 2 of 24 answer 500. Integration: 13 of 24 on a demo pack, 10 of 24 on a tenant workspace. `TransactionException` in `OntologyStore.__init__`, which runs `create or replace macro` (a write) on every read. The walk hit it by just opening Approvals on Harborview Bank. Demo packs are shared by every org, so normal traffic will hit it | `v-banking_aml-desk-Approvals.png` | api |
| QA-04 #54 | P1 | Sign-in rate limit behind a proxy | Read `api.py` `LoginLimit` and `hosted.serve`. Locally: 10 wrong logins for one account, then a correct login for any other account from the same address | One person's typos lock only that person, or that client | The bucket is `(path, socket address)`, and both servers run with `proxy_headers=False`. Behind Cloudflare, Railway or any load balancer, every customer has the proxy's address, so 10 attempts a minute is the budget for all customers together. One script locks everyone out of sign-in, sign-up and invites. Locally, 10 wrong logins for org B and then org C's correct password: 429 `too many sign-in attempts`, `retry-after: 60` | API | auth, deploy |
| QA-05 #55 | P1 | Password rules | Sign up with a password of 8 spaces, or `password` | Refused, with a rule the field states | Both create an org and a session. The only rule is `len >= 8`. The field has no `minlength` and states no rule | `s-spaces-password.png` | auth |
| QA-06 #56 | P1 | Back, forward, deep links | Open a workspace, click Ask, then Audit, then press Back | Back goes to Ask. A link can open a view | The URL stays `/console/` on every view. Back leaves the app to the previous site (`about:blank` in the walk). `/console/#ask` in a new tab opens Workspaces. Reload does keep the view, through `iw.last` | `n-back-from-audit.png`, `n-deep-link.png` | console |
| QA-07 | P2 | Two devices | Sign in on a laptop, then sign in as the same person on a phone, then use the laptop | Both sessions live, or the first one is told why it ended | `_open_session` deletes every other session of that user. The laptop's next call is 401 and it drops to the door with no word why. Two tabs share one session, so they are fine | API (`/auth/me` 401 for the first token) | auth |
| QA-08 | P2 | Sign out in one tab | Open two tabs, sign out in one, click Audit in the other | The other tab goes to the door | It keeps the signed-out user's email, principal id and workspace list on screen. Its next call shows `no session` in a red box and stays put: `req()` only reloads on a 401 when it sent a token | `s-second-tab-after-signout.png` | console |
| QA-09 | P2 | Viewer screens | Invite a viewer, accept, open Pipeline and Boards | Writes the server refuses are hidden or disabled, with the reason | Run the pipeline and Create with starter tiles are live buttons. The server refuses with a clear 403, so nothing breaks, but the screen offers what the role cannot do. Sources hides its writes correctly | `r-viewer-Pipeline.png`, `r-viewer-Boards.png` | console |
| QA-10 | P2 | Create from upload over the API | Upload `tests/fixtures/ingest/messy/claims_export.csv`, profile, then `POST /workspaces {from_upload, spec, slug}` with only the proposal's `workspace` (no `records`, no `silver`). Run, propose, accept | Same result as the wizard: the trailer skipped and nulls cleaned | A `ClaimsExport` titled `*** END OF EXTRACT - 8 RECORDS ***`, and objects holding `NULL`, `N/A`, `0000-00-00` and two date formats as text. The wizard path is clean, because it sends `records` and `silver`. The API defaults both to off, so it ignores the profiler's own proposal | API | api, ingest |
| QA-11 | P2 | Header-only CSV | Upload `id,name,amount\n` | "This file has a header and no rows" | Accepted and profiled as `field_1`, `field_2`, `field_3`, with the header as a data row. `_is_header` needs rows to compare against | `u-header-only-csv.png` | ingest |
| QA-12 | P2 | Unicode headers | Upload a CSV with header `Ünït Prïce €` | `unit_price` | `n_t_pr_ce`, shown in Ask as `N t pr ce`. `snake()` drops every non-ASCII letter instead of folding it (NFKD) first | `j-nasty-06-ask.png` | ingest |
| QA-13 | P2 | Malformed request bodies | `POST /auth/signup {}`, or a body that is not JSON | A sentence | Raw FastAPI JSON: `[{"type":"missing","loc":["body","email"],...}]`. `api.js` would show it with `JSON.stringify`. The console's own forms do not send these, so only an API caller sees it | API | api |
| QA-14 | P2 | Data explorer row counts | Finish the wizard on `ingest/join`, run the pipeline a few more times, open Data explorer | `customers · 6 rows`, as the view it opens says | The count grows by 6 every run: `24 rows` after four runs (shot), `30` after five on another org. The list counts the all-runs table and labels it with the latest-run name. `select count(*) from bronze_customers` is 6 | `v-qa-desk-Data_explorer.png` | console, api |
| QA-15 | P2 | Phone width | Open any view at 390x844 | The view, with the rail tucked away | The full rail (about 20 links) stacks above the view, so every tap changes content below the fold. No horizontal scroll, which is good | `p-phone-ask.png`, `v-qa-phone-Ask.png` | console |
| QA-16 | P2 | Accessibility | axe-core on every desktop view | No critical violations | `select-name`, critical: the sidebar's workspace select has a `div`, not a label (76 view loads). `label`, critical: the Principals input. `aria-required-children`, critical: the Platform map SVG. `scrollable-region-focusable`: Training. No contrast violations. Keyboard on the door: every stop has a visible focus ring | `v-qa-desk-Principals.png`, `v-retail-desk-Platform.png` | console |
| QA-17 | P2 | Speed on the fixtures | Wizard on `ingest/join` and on `tenant_ws` | Each step under 2s | Accept to Ask 2.9s (join), run 2.3s (tenant_ws). Every other step is under 2s, and every view opens in under 2s. My own 50k-row and 30 MB files took 2.5s to profile, 2.3s to run and 5.4s accept to Ask, and all reached a cited answer | `walk.json` | ontology, jobs |
| QA-18 | P3 | Copy | `grep -c $'\u2014' console/dist/assets/*.js` (U+2014, the em dash) | 0 | 1: the empty time cell in Pipeline. API messages have none | none | console |
| QA-19 | P3 | Copy | Open any page | Plain words for a customer | The sidebar shows `acting as user:<32 hex>`. Badges say `evals green on this machine` on a hosted product | `v-retail-desk-Platform.png` | console |
| QA-20 | P3 | Platform map | Open Platform at 1440 | Four lanes fit | The SEMANTIC lane is cut off at the panel edge | `v-retail-desk-Platform.png` | console |
| QA-21 | P3 | Consistency | Wrong password at the door, then any refusal | One voice | Server messages start lowercase (`that email and password do not match`) and the page copy is sentence case. `sign out` in the sidebar and `Sign out` in the wizard. The error box is wider than the card above it | `s-wrong-password.png`, `r-viewer-after-join.png` | console, api |
| QA-22 | P3 | Copy | 11 sign-ups in a minute from one address | Words that fit | A sign-up is refused with `too many sign-in attempts` | API | auth |
| QA-23 | P3 | Headers | `curl -I /console/` | HSTS and a permissions policy on the hosted app | CSP, `nosniff` and `no-referrer` are set. No `strict-transport-security`, no `permissions-policy`. Cloudflare can add HSTS at the edge, so this may be a deploy line rather than code | API | deploy |
| QA-24 | P3 | Names | Upload `50k-unicode.csv` | A type name a person would choose, or an easy rename | `C50kUnicode`, asked as `c50k unicode` | `j-nasty-05-ontology.png` | ontology |
| QA-25 | P3 | Dates | Open Pipeline, then an object | One date format | Pipeline says `11/6/2026, 7:28:29 PM` (browser locale). Objects store `2024-02-03 00:00:00` for a date column | `r-viewer-Pipeline.png` | console, ontology |

Already filed and still true, so not refiled: #31 a viewer cannot Ask (`r-viewer-after-join.png`), #32 the sign-up decoy, #37 the session token in localStorage, #36 ruff is not in CI (`ruff check .` has 90 lines on main).

## What held

| Area | Result |
|---|---|
| Journey, 3 orgs | Clean CSVs, messy CSVs, and my 50k-row unicode file with a fixed width file all went from sign-up to a cited answer in the browser, with no refused call and no page error (`j-*.png`) |
| Isolation | Org B replayed org A's real ids on all 81 routes in `isolation_routes.json`: 81 of 81 answered 404, with no A value in any body. Path traversal and NUL in a workspace name: 404. A's controls: 200. In the browser, B with A's workspace in `iw.last` sees nothing of A (`i-b-with-a-last.png`) |
| Roles | Viewer cannot request (403). A requester cannot approve, with or without a body `approved_by` (403). Admin cannot invite above itself. Members cannot invite. Invites are single use. The 5-seat quota counts open invites and says so |
| Sessions | A token in a query string is refused. The old token is 401 after sign out. An expired token sends the browser back to the door. No session token, password or invite token in any server log. My model key canary was refused (422), so I did not prove the key |
| Uploads | Empty, `.xlsx`, a zip named `.csv`, `<script>` and `../` names are refused with plain words. 30 MB and 80 MB files land (cap is 1 GiB). A JSON body over 2 MB is 413 |
| Demo packs | Run, act, decide and delete on a demo pack: 403 `demo packs are read only` |
| Ask | SQL-ish and prompt-injection questions are refused as out of scope. Rules decide |
| CORS | A foreign origin gets no `access-control-allow-origin` and a 400 preflight |
| Errors | Every 4xx I hit shows a sentence, except QA-13. A 500 shows `internal error` and a request id, never a stack |
| Bundle | 290 KB of JS, 85 KB gzipped |
| Logs | One traceback in the whole session, QA-01, logged as a structured `request.crashed` with the stack server side only |

Every view on the tenant workspace and on all five demo packs opened without an error at both widths, except the Approvals 500 in QA-03.

## Launch verdict

Not ready. One P0 blocks it: G2 and G6 cannot ship together as they stand, because a clean-looking merge 500s every governed route on a customer workspace (QA-01). Five P1s must also be fixed first. The same merge hides the Approvals view that G6 depends on (QA-02). Main itself fails about one read in twelve with 12 requests in flight on a shared demo pack (QA-03), and one attacker behind the production proxy can lock every customer out of sign-in (QA-04). Passwords need a real rule (QA-05), and views need real URLs (QA-06). Fix those six and I would launch. The rest is polish. The parts that matter most for trust held under everything I threw at them: isolation, roles, approvals, and the journey from a messy file to a cited answer.

## Re-run, 23 December 2026

I ran the walk again on main plus #58, #46 and #45, with QA-01 and QA-02 fixed. Same setup as before: SQLite, local disk, headless Chromium, both widths, axe-core 4.10.2. The build was `0f46452`.

| What | Result |
|---|---|
| The walk | 10 passed. Every view on the tenant workspace and the five demo packs opened with no error and no refused call. No server error in the log |
| QA-01 #51 | Fixed. Every governed route answers on a customer workspace. The proof is `tests/e2e/test_journey.py`, which ends on an approved action, and `test_tenant_reads.py` |
| QA-02 #52 | Fixed. The walk shows Approvals in the rail on a customer workspace. It never presses Approve, so the proof that an owner can is `tests/test_console_actions.py`, in a browser |
| QA-03 #53 | **Still open.** 24 reads of a demo pack, 12 at a time: 2 answered 500 on this build, and 4 on an earlier one (`6177694`) |
| QA-04 #54 | **Still open.** Not touched, not re-tested |
| QA-05 #55 | **Still open.** Eight spaces still make an account |
| QA-16 | **Still open.** The same critical axe findings, `select-name` on every view first |
| QA-06 #56 | **Still open.** Back still leaves the console, and `#ask` still opens Workspaces |

A review of the merge found defects this walk does not look for: an approval that said applied and changed nothing, a refused request that cleared someone else's, and approved changes lost at the next run. They are fixed here with tests, and the build log has the story.

**Verdict: still not ready.** The P0 is closed. Four P1s are left: QA-03 to QA-06.

## Re-run, 24 December 2026

I ran the walk on main plus #47, #48 and #59, none of them landed yet. Same setup: SQLite, local disk, headless Chromium, both widths, axe-core 4.10.2. The walk now signs in with the session cookie. The build was `75b1b02`; the commit after it adds this report and one password rule, which has its own test.

| What | Result |
|---|---|
| The walk | 10 passed, in two parts because the first hit my time limit after four. No server error in the log. I did not keep its output |
| QA-03 #53 | Fixed. 120 reads on each of two demo packs, 12 at a time: 240 answers of 200 |
| QA-04 #54 | Fixed in the app and the Worker, with tests. **Open through coconutlabs.org:** there the Worker sees Vercel until the site sends a shared key. Nothing ran behind a real proxy |
| QA-05 #55 | Fixed. 12 characters, not on the breached list, not one character repeated. The field says "at least 12 characters" |
| QA-06 #56 | **Still open.** Back still leaves the console, and `#ask` still opens Workspaces |
| QA-16 | **Still open.** The same critical axe findings, `select-name` first |

**Verdict: still not ready.** QA-06 is left in the console, and the site's half of QA-04.

## Re-run, 25 December 2026

I ran the walk on main plus #47, #48, #59, the fix for #56, #49 and #50, none of them landed yet. Same setup: SQLite, local disk, headless Chromium, both widths. The build was `1b3f8d6`. The commits after it change the promotion gate, two late moves in the console and tests, and the full suite ran on them.

| What | Result |
|---|---|
| The walk | 10 passed in 10 minutes. No server error in the log. I did not run axe this time |
| QA-06 #56 | Fixed. Back goes from Audit to Ask, Forward and reload go to Audit, and `/console/#ask` opens Ask. The walk now fails if any of these breaks. Every view, settings tab and wizard step has an address |
| Isolation | New check: org B opens a link to org A's workspace. It reads the same as a link to a workspace that never existed |
| QA-04 #54 | **Still open through coconutlabs.org.** Needs the site's half |
| QA-16 | **Still open.** Not touched |
| #22, #26 | Re-tested on main `648c5f5`: the real wizard in a browser goes from sign up to a cited answer, on clean files and on files with duplicate rows. 9 passed. Both can be closed |

New on this build: the Gold screen and the Run board. A review of the two found approved changes that could never ship and shipped changes that did not stay. They are fixed with tests, and the build log has the story. Open on the Run board: no screen writes the permit a promotion needs, so a customer must add it to `policies.yaml`, and until then an approval is refused with that reason. (Closed the same day, after this walk: an admin gives it on the board. See the build log.)

**Verdict: every P0 and P1 of this report is closed in the code except the site's half of QA-04. Still not ready to launch until that is done and these series are on main with CI green.**

## Re-run, 27 December 2026

I ran the walk on `46e8495`: main `9a92eef` with the layout fix (#62) on top, which was not merged when I ran it. Same setup: SQLite, local disk, headless Chromium, both widths, axe-core 4.10.2. The walk never reached the layout fix itself: it made no silver draft, card or promotion. The proof for #62 is its own tests and CI.

| What | Result |
|---|---|
| The walk | 10 of 10 passed. I ran it in two parts of five, and then the part with the views a second time with the demo packs built. In that repeat every view on the tenant workspace and the five demo packs opened with no error and no refused call. One button was refused with a plain reason: `Draft silver from the silver draft`, on a workspace with no draft yet (422). No server error in the logs |
| QA-01 #51, QA-02 #52 | Fixed on 23 December. Not looked at again here, CI holds their tests |
| QA-03 #53 | Fixed. 120 reads on each of two demo packs, 12 at a time: 240 answers of 200 |
| QA-05 #55 | Fixed. Eight spaces, `password`, twelve spaces, `passwordpassword` and sixteen times `a` are all refused, each with a reason |
| QA-06 #56 | Fixed. Back, Forward, reload and `/console/#ask` go where they should, and the walk fails if they do not |
| QA-04 #54 | **Still open through coconutlabs.org.** Needs the site's half. Not tested again |
| QA-16 | **Still open.** `select-name`, `label` and `aria-required-children`, all critical, and `scrollable-region-focusable`, serious, on Training |
| QA-17 | **Still open.** A run takes 2.3 to 3.3 s and accept to Ask 2.9 to 6.9 s. Profile to Map took 2.6 s for the 50k-row file, which is also the top of both ranges. Other tests ran on the same machine, so read these as rough |
| QA-18 | **Still open here.** One em dash in the shipped console. The demo branch (#44) removes it |

If the demo packs are not built, Loads and Agents on them answer 404 with `run the pipeline first`. My first pass hit that, because I had not run `ironwright run --pack all` as the deploy guide says. It was my setup and not a defect.

Not covered here: Postgres, compose, the object store and a real proxy. CI's `hosted-smoke`, `e2e` and `cf-check` jobs were green on `46e8495`.

**Verdict: not ready to launch yet, and the list is short.** The P0 is closed, and so is every P1 except the site's half of QA-04. That half and the layout fix (#62) must land before a customer gets in. The accessibility findings are P2, and I would fix them early.

## Cross-ticket asks

- G2 and G6 both need a rebase onto main, and whoever merges second must run `ruff check --select F821` and `tests/test_console_actions.py` on the result.
