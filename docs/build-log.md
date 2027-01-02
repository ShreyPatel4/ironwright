# Build log: what the evals caught

These are real bugs I hit while building Ironwright. Each one was caught by an eval or a test, not
by reading code. They're the best part of the project to talk about, because they're the kind of
thing that goes wrong in real migrations.

## 1. Validation before authorization leaked information

**Symptom.** The safety test "agent cannot cancel a shipment" failed. The action came back
`rejected: missing param reason` instead of `denied`.

**Cause.** `act()` checked parameters and preconditions before policy. A forbidden caller got
told how to make a well-formed request.

**Fix.** Policy runs first, always. The test now asserts the stronger property: without
permission, the action never applies, whatever else is wrong with the request.

## 2. A policy limit with no escalation path

**Symptom.** Supply chain agent accuracy dropped on expensive shipments. Expedites over $500 were
denied, and the agent had nowhere to go.

**Cause.** The limit was right, but the design stopped there. Real teams have an approval route.

**Fix.** Added `propose_expedite`, an approval-gated action, plus a fallback in `usecases.yaml`.
Now the trace reads: expedite denied by policy, propose_expedite needs approval, human approved,
applied.

## 3. Block vs quarantine

**Symptom.** In insurance, one semantic check (loss reported before it happened) blocked the
whole claims table, so every downstream layer was empty.

**Cause.** Two FNOL rows from an app with a bad clock. Blocking the table punished thousands of
good rows for two bad ones.

**Fix.** A third severity, `quarantine`: bad rows go to `claims_fnol__quarantine` with the check
name, good rows publish. The evals check that exactly the planted rows were quarantined.

## 4. The eval was right and the ground truth was wrong

**Symptom.** Insurance agent accuracy was 70%. The confusion matrix showed the agent sending
"fast track" claims to coverage review.

**Cause.** The agent was correct. The generator was creating claims on policies that had already
expired, and labeling them fast track. The eval disagreeing with the agent exposed a bug in the
test data.

**Fix.** Claims now land within the policy's effective window. Lesson: when an eval fails, check
the ground truth before you "fix" the model.

## 5. The legacy report was wrong too

**Symptom.** Reconciliation failed for banking: the new CTR counts were higher than legacy.

**Cause.** The legacy job only flagged single cash transactions over $10,000. It never
aggregated same-day deposits, which the rule requires.

**Fix.** Not a code fix. A `known_differences` rule documents it (new > legacy is expected,
here's why), so cutover can proceed with the difference explained instead of hidden.

## 6. The route sweep could not see the routers

**Symptom.** The test that sends no token to every route crashed on an entry with no `path`. My
structural check for the `X-Principal` header then found nothing at all, not even the one route I
knew still declared it.

**Cause.** Newer FastAPI keeps an included router as one lazy entry in `app.routes` instead of
flattening it. A flat loop either crashes or skips every included route, and `pyproject.toml` lets
the version float, so which one you get depends on the install.

**Fix.** The walker recurses into includes and fails on anything it cannot classify. The sweep also
asserts it reached one route from each included router. It passes on FastAPI 0.143 and 0.162.

The same sweep caught `/docs`, `/redoc` and `/openapi.json` answering with no token. They sit outside
route dependencies, so I turned them off. And a test with a real token caught `POST /actions/{action}`
taking its actor from the request body, which let any session act as an agent. The actor now comes
from the session.

A real parked approval caught one more. `approved_by: "agent:spoofed"` on `/decide` applied the action.
It now gets a 422. A role can still sign, because tying a person to a role needs a model I don't have yet.

## 7. A delete that could leave the data root

**Symptom.** A new test sent `DELETE /workspaces/%2e%2e` and the folder above the data root was gone.
The same spelling on `GET /workspaces/%2e%2e/organization` returned an `org.json` planted up there.

**Cause.** The server decodes `%2e%2e` to `..`, and that is one path segment, so it matches the route.
Only create checked the name. Read and delete joined it straight onto the data root. Delete trusted
`scenario.yaml` as proof that I made a folder, and any folder can hold one of those.

**Fix.** Every request value now goes through `safe_child`: a regex on the name, then the resolved path
must equal `root/name`. Delete needs a marker written at create that names the folder. Create refuses
any folder that already exists.

The same tests found two quieter ones. An organization named `auth` moved into the credentials folder,
so deleting it deleted the credentials. And the slug regexes used `$` with `.match`, which lets a trailing
newline through. Those are now a reserved name and `fullmatch`.

## 8. A write that starts like a read

**Symptom.** The new SQL attack table failed on its first run. `with x as (select 1) insert into ...`
got past the guard, at the Explorer and at board save. So did update, delete, unicode semicolons
and a NUL byte. Every engine error also sent DuckDB's raw text back to the client, paths included.

**Cause.** The guard was a regex on the first word, copied into two files. `WITH` looks like a read,
but DuckDB's parser calls that statement an INSERT. The parser also stops at a NUL, so it can see
less of the string than I do.

**Fix.** One guard in `sqlguard.py`. It keeps the text checks and adds the real parser. I need both,
because `pragma version` parses as a SELECT. Clients now get a short category and an error id, and
the full text goes to the server log. The engine lockdown held throughout: no attack in the table
read or wrote a file, before or after the fix. The guard was the part that was wrong.

## 9. A cell could cite evidence with no model in the room

**Symptom.** I planted `[ev:fake#note]` and a markdown link in a cell for the prompt boundary test.
Both showed up in the Ask answer and in the agent narrative, with the LLM set to offline. The agent
still reported `grounded: True`.

**Cause.** I only ever guarded model output. The templates interpolate cell values too, and
`web/app.js` draws anything shaped like `[ev:...]` as a citation. On the synthetic packs no cell ever
said anything like that, so nothing caught it.

**Fix.** Templates go through the same guardrail as model text, and each cell is scrubbed on its own
so the authored sentence survives. Lesson: untrusted text has more than one way out. Guard the exit,
not the one path I was thinking about.
## 10. The MCP server could not start, and nothing noticed

**Symptom.** The first test that built the MCP server died on import: `No module named
'mcp.server.fastmcp'`.

**Cause.** `pyproject.toml` asks for `mcp>=1.2` and the lockfile had moved to 2.3, which renamed
`FastMCP` to `MCPServer`. The README advertised `ironwright mcp`, but no test ever built the server
and the CLI imports it lazily, so the whole suite stayed green.

**Fix.** Moved to `MCPServer`, and `tests/test_posture.py` now builds the server and calls its tools.
Lesson: a surface with no test is a claim, not a feature.

## 11. A 404 proves nothing until the owner gets through

**Symptom.** The first isolation sweep passed for B on every route. Then I added the other half, where A walks the same routes and must get past the gate, and it failed on `DELETE /workspaces/{name}/boards/{slug}`.

**Cause.** The bug was in my test. It deleted the workspace partway through the sweep, so every later route was 404 for A too. But it showed me what the B half alone is worth: a gate that refuses everyone passes it, and so does a test aimed at a name that never existed.

**Fix.** The delete goes last. Each route now has to do three things: stop B, give B the same bytes it gets for a name nobody has, and let A through. I also broke the gate on purpose in seven ways and watched the file go red each time. Lesson: every "cannot see" test needs a "can see" twin, or it only proves the request failed.

## 12. Green on my branch, red on the merge

**Symptom.** Everything passed for me, then CI failed `test_rate_limit_window_expires` and the threat model link check. Neither test was in my tree.

**Cause.** S5 merged to main after I branched, and a pull request tests the merge. S5 brought a login limiter, and I had written a small one because S5 was not there yet. Stacked, each kept its own clock, so mine kept refusing after S5's let go. I had also deleted a test the new threat model links to.

**Fix.** I rebased, deleted my limiter, and pointed S5's at signup and accept-invite too, so there is one limiter on one clock. Lesson: fetch and rebase before the last test run, because the tree I test has to be the tree that merges.

## 13. The contract's own example did not parse

**Symptom.** The first run of the tenant fixture failed with `sources.claims.columns: unknown key 2)`.
The fixture used the column spelling from contract 3 word for word.

**Cause.** `{name: amount, type: decimal(12,2)}` is a YAML flow mapping, so the comma ends the value.
YAML reads `type: decimal(12` and a bare key `2)`. I wrote the example without ever loading it.

**Fix.** The loader puts the two halves back together, so the contract's spelling works, and a test
loads the example as written. Strict validation found this. A loose loader would have stored a broken
type and carried on. Lesson: load the examples in a contract before you build on them.

**Same run, second catch.** `private_dir` only closes folders it creates. A `tenants/` folder that
already existed with mode 0755 stayed open, so every org's folder name could be listed. `ensure_tenant`
now tightens the whole tree on every create.

## 14. A grant that outlived the run

**Symptom.** `make demo-check` was green on a clean data dir and red on the second run. The step
"a grant is policy the serving engine consults" reported BROKEN, because the first check, which should
deny, already allowed.

**Cause.** I moved the demo packs to `demo/<pack>/`, but `orgpolicy._target_dir` still built
`data_root()/<pack>` by hand. Generated policy landed outside the folder `generate` wipes, so grant
`esc-0001` from the last run stayed in `data/retail/policies.generated.yaml` and kept permitting. The
suite stayed green because every test starts from an empty root. Only a reused data dir shows it.

**Fix.** `_target_dir` asks `PackPaths`, and a test writes a grant, regenerates and expects no rules.
Lesson: when a path moves, grep for everyone who spelled it by hand, and run the gate twice on one dir.
## 15. A race test that a dead thread could pass

**Symptom.** I removed the claim lock on purpose to see the race tests fail. SQLite failed. The
Postgres half of the one-running-per-org test stayed green.

**Cause.** Without the lock, a worker hit the unique index and died with an `IntegrityError` on its
thread. The test only counted what the surviving threads held, and that count was still right. A
thread that dies leaves fewer claimers, which hides the very race the test exists to find.

**Fix.** The race helper now fails on any thread error, and the global cap has its own test with one
job per org, so only the cap can stop a claim. Lesson: a concurrency test has to prove every thread
finished, not just check the final tally. And delete the safeguard once to see the test go red.

## 16. The profiler looked right until I ran it on a real file

**Symptom.** My hand built fixtures passed. Then I pointed the profiler at what the retail generator
really writes. `STORMAST.dat` got a boundary in the middle of `Brightline #101`, and a join came back
between `field_3` and `field_1`. The join was real, by luck.

**Cause.** One blank column after text that never changes is not a field gutter, it is a word break
in a constant. And `difflib` scores `field_3` and `field_1` as similar, but I made those names up, so
they are no evidence of anything. My own review found a third one the same day: capping a column's
values at the first N seen meant two big files in different row orders compared different slices of
the ids and reported no overlap.

**Fix.** A lone gutter after constant text is not a boundary. Generated names and siblings like
`addr_1` and `addr_2` score zero. The value cap is now a fixed hash sample, so both sides keep the same
slice. The real generator files are in the test suite now. It pins the two boundaries alignment can
never see too (abutting unpadded digits, abutting single letters), so that limit is written down and
not a surprise. Lesson: a fixture I built only proves what I already thought of.

## 17. My proposal passed my copy of the schema and failed the real one

**Symptom.** T2 merged, so I ran a proposal through it end to end. `create_workspace` refused two of my three fixtures. One had `type: bool`, the other had `header` in a fixed width layout. A UTF-32 file would have failed too.

**Cause.** Until then the check was `validate_contract3`, my own strict copy of contract 3. I wrote it from the same reading of the contract as the code it checked, so it agreed with me. The contract never spells out a flag type, and T2 chose `boolean`.

**Fix.** The proposal now says `boolean`, leaves `header` off fixed width layouts, and leaves out a file the run cannot read, with a decision saying why. A fixed width header is on the record as a contract gap. The test now calls T2's validator, and each fixture goes from upload to a green `run_workspace`. Lesson: a stand-in for someone else's check only proves I agree with myself, so replace it the day the real one lands.
## 18. A key edit could pick what the proposer never would

**Symptom.** Reading the first golden proposal, I saw `premium` marked unique. A new test confirmed that a `set_key` edit took it, and took `loss_date` too.

**Cause.** The proposer refuses measures and dates as keys, but the edit path only asked if the column was unique. Three policies with three premiums are unique today and collide on the next load. The same rule lived in one of the two places that needed it.

**Fix.** `set_key` applies the same type rule, with a test for each. Lesson: a human edit goes through the rules a proposal goes through. Approving something does not make it valid.

## 19. A typo that read as a full org

**Symptom.** With every member seat taken, inviting `not an email` answered 429 instead of 422.

**Cause.** The seat check runs before the invite does, and it compared the raw text to the seats. The
invite is what validates an email, so it never got to speak. The admin would be told to free a seat to
fix a typo.

**Fix.** The seat check cleans the email the same way the invite does, and steps aside when it cannot, so
the invite refuses it in its own words. While I was there I took out `pydantic` on `PUT /llm-key` and put
it back to see what it does: its 422 echoes the body, which here is a live key. That route reads its own
body, and the leak test sends the three shapes that echo.

## 20. Two doors that opened after I checked

**Symptom.** My PR said Ask was the only model call a tenant could reach, and that runs had two doors.
Both were true when I wrote them. Rebasing onto the ontology proposer made both false, and every test
stayed green.

**Cause.** The proposer's job builds its own `LLM()` when asked to narrate, so a member could queue it
over and over on the platform key with no limit, and past an org's own key. Accepting a proposal queues a
run straight on the store, so it never met the runs limit. Nothing in my suite could notice a new call site.

**Fix.** Both now go through `quotas`. Out of tokens, the proposal is still made and the paragraph is left
out. Out of runs, accept refuses before it writes. The lesson: grep for `LLM(` and `.enqueue(` on every
rebase, because a limit only holds at the doors it knows about.

## 21. A settings table that named my home directory

**Symptom.** The new security tests went red in two places I had assumed were fine. Any tenant could
run `select * from duckdb_settings()` on the locked connection and read `secret_directory`, which
holds the server's home path. And `orgpolicy.read_org("..")` read an `org.json` above the data root.

**Cause.** Locking DuckDB's configuration stops a query changing a setting. It does not stop a query
reading one, and I had blanked only the temp directory. The traversal was hidden by the app gate,
which refuses `..` first, so nothing tested the module on its own. The escalation shape checks had a
smaller miss: `$` with `re.match` lets a trailing newline through.

**Fix.** `apply_limits` blanks every directory setting, both modules go through `safe_child`, and the
shape checks use `fullmatch`. Lesson: "locked" and "hidden" are different promises, and a gate in
front of a module is not a test of the module.

## 22. A fast worker skipped the step I wanted you to read

**Symptom.** The wizard test uploaded two files and waited for the Profile heading. It got Map. Some runs passed and most failed.

**Cause.** After an upload the wizard asked the server which step comes next. That is the right question on a resume and the wrong one here. When the worker finished the profile before the reload came back, the server's honest answer was Map, so you never saw the types, keys and joins you were meant to check.

**Fix.** Upload now names the step it wants, and every other step still asks the server. Lesson: "the furthest step you could be on" and "the step you should look at now" are different questions. They only look the same when the worker is slow.

## 23. Every slice was green and the journey did not connect

**Symptom.** The first walk of the whole journey stopped at step three. T1, T3 and T4 had each passed
their own tests, and a customer still could not get from an upload to an answer.

**Cause.** Each break sits between two slices, where no test of either one looks. `POST /jobs` answers
404 for a workspace that does not exist yet, and a profile job runs before one can. Nothing over HTTP
calls `create_workspace`. `GET /workspaces` never lists a tenant workspace. `_pack()` answers 404 for
one, so Ask cannot reach it. A stub profile handler and a fixed width `header` key were on that list too,
until T3 fixed both.

**Fix.** Not mine to make, since these files belong to other slices. Each break is now a strict xfail
in `tests/e2e/test_journey.py` that names who it waits on, and goes red the day it is fixed. One already
did: T3's fix for the `header` key turned its test red at my rebase. Lesson: a contract between two
slices needs a test that crosses it, so walk the whole path early.


## 24. A slug decided whose rules a tenant's Ask ran on

**Symptom.** W2 reported a `live_engine` hazard on Ask. A test filed rules under a tenant's slug at the data root: a forbid on every read and a permit on every action. The tenant's engine picked them up.

**Cause.** `live_engine(name)` reads generated policy and escalation grants from `data_root/<name>`, one namespace across every org. It was built for packs and scenario orgs, where the name is unique. A tenant slug is unique only inside its org. The caller also swallowed every exception, so a failure left the request on whatever engine it already had.

**Fix.** A tenant passes its pack. It gets the rules in its own folder plus a default read for people, and it never touches the shared namespace. Errors there are no longer swallowed. Lesson: a name is an identifier only inside the scope that made it unique.

## 25. Making a workspace over HTTP would have opened another org's scenario

**Symptom.** Writing `POST /workspaces` for a tenant, I read the gate and tried it with the guard off. Org B took the slug `o<org A's 8 hex>-north`, the spelling of org A's scenario folder. B then read A's organization and deleted it. Both answered 200, and A got a 404 on its own data.

**Cause.** `can_see_workspace` says yes as soon as the org holds a folder with that name, and the scenario routes then read the shared folder by the same name. Nothing could reach this while tenant workspaces were only made behind the API.

**Fix.** The route refuses that spelling, demo pack names and any existing scenario folder, in one answer that does not say whether the folder exists. The gate itself is T1's, so the deeper fix is a cross-ticket ask on the PR. Lesson: a new way to create a name is a new way to collide with every rule that trusts names.

## 26. Two runs inside one second lost every object

**Symptom.** My test re-proposed an ontology after a rebuild and got "no object named Customer". A near copy of that test passed.

**Cause.** A run id is the clock to the second, and a bronze view keeps only the newest id. Two runs inside a second share an id, so the view holds each row twice, no column is unique, and the proposal finds no keys. Small files really do run this fast. I first blamed bronze keeping every run, and my strict xfail on that story passed by chance on its first outing.

**Fix.** `lake.py` is outside my ticket, so a frozen clock pins it with a strict xfail, and the fix is a cross-ticket ask. Lesson: when a test passes in one runner and fails in another, look for a clock before writing down a cause.

## 27. A refresh credited the wrong file with the run

**Symptom.** A new test uploaded the next extract while a run was going. The run loaded v1, and when it finished, v1 had no runs and v2 had one. v2's bytes were never in bronze.

**Cause.** I recorded the run against the newest version once the run ended. A run can take minutes, and the next file does not wait for it. So asking for v2's rows would have handed back v1's, with no error anywhere.

**Fix.** A run belongs to the version whose upload the pack actually loaded, found by its upload ref. The drift gate, the rebuild, the record and the version compare all use that one answer. Lesson: "latest" is a question about a moment, so pin it when the work starts.

## 28. The demo gate fails six hours a day where I sit

**Symptom.** `make demo-check` went BROKEN on "a grant is policy the serving engine consults". Clean main failed the same way on this laptop while main's CI was green.

**Cause.** The script grants until tomorrow by `date.today()`, which is local. A grant dies at the start of that date in UTC. At 20:53 on this laptop, UTC is already on the next day, so the grant was dead the moment it was made. CI runs in UTC and can never see it.

**Fix.** Not mine to make, since `scripts/demo_console_check.py` is outside my ticket. I ran the gate with `TZ=UTC`, and the fix is a cross-ticket ask: take the date from UTC. Lesson: a gate that only passes in CI's timezone is a clock test nobody meant to write.

## 29. Every route read as unmatched

**Symptom.** My first request line said `route: unmatched` for `/jobs`, and the requests counter had no `/jobs` series at all. The status, the ids and the timing were all right.

**Cause.** Two separate walls. `BindPrincipalHeader` copies the ASGI scope when sessions are on, so `scope["route"]` and `request.state.ctx` never come back out to a middleware outside it. That one only shows with the door closed, which is why these tests run with it closed. Then, when I matched routes myself, FastAPI 0.143 turned out to keep each included router behind a single object whose `matches()` says yes and names no template.

**Fix.** The middleware flattens the routes itself, the way the isolation sweep does, and matches compiled templates. It reads the session itself, before the app runs, so a logout still logs who asked. That is one more session lookup per request with a token. I asked for a cheaper way in the PR.

## 30. A crash could quote a cell into the server's log

**Symptom.** I wrote a test that a crash logs its type and not its message. It passed, and it proved nothing: my new route sat behind the gate, so the test got a 401 and the handler never ran. With a session it reached the handler, and I saw what my middleware would have done next, which is raise.

**Cause.** Raising hands the exception to uvicorn, which logs the traceback with the message. My JSON line was clean and the line beside it was not. The worker had the same problem: `traceback.print_exc` on its loop, and a SQLAlchemy error prints the parameters it failed on, including a job's error text.

**Fix.** The middleware answers the 500 itself, with the request id, and logs the type plus file and line. So does the worker. The formatter also writes any exception passed as a log argument as its type, which covers `sqlguard` logging raw DuckDB errors without touching it. The lesson: a leak test has to prove its canary reached the leak point first, so these tests now assert that before they scan.

## 31. A trailer row became a business object

**Symptom.** A fixed width file ending in `END OF FILE  RECORDS=000006` gave the store an object titled
`END OF`. A CSV ending in `TOTAL ROWS: 9,,,,,,` gave silver 10 rows from 9 records. The run said
`0 flagged` and every eval passed.

**Cause.** The profiler saw the trailer and said so on Map, and nothing downstream could act on it.
Contract 3 has no field for a skip, so the finding stopped at a sentence. No check looked for one either,
so green only meant the row had landed.

**Fix.** The profiler proposes the skip with the count, and the human can turn it off on Map. The choice
lives in `records.yaml` beside the spec, so `workspace.yaml` stays contract 3. Quality now flags what was
skipped, a trailer left in, and a trailer count the file does not meet. The first version I sketched cut the
last N lines. That would have dropped a real record from every refresh without a trailer, so the reader only
skips a record that still looks like one, and a test holds it to that.

## 32. Export then delete lost the work

**Symptom.** A wizard workspace with 17 silver rows exported a 2,460 byte zip with no rows in it. Delete is
thorough, so doing the two in order left nothing.

**Cause.** Export took gold tables, and the wizard makes no gold models. Every test used the fixture
workspace, which has gold, so they all passed on the one shape a real customer never has.

**Fix.** The zip holds silver and gold as Parquet and the skip decisions, and the manifest counts tables and
rows. The screen says those numbers instead of bytes, and the delete panel warns when there is no export or
the latest one holds no tables. A test now exports, deletes the org, and checks every table and row count from
the zip alone.

## 33. A tenant could approve its own action by naming someone else

**Symptom.** My first request test on a tenant workspace got a 404 on approvals, decide, act, audit and the object pages, with the workspace right there. Writing the self-approval test, I read decide and saw it would have let an admin who asked approve anyway, by putting the owner's principal in the body. The test sends exactly that body.

**Cause.** Two gaps. Every one of those routes loaded through `_pack()`, which only knows the demo packs, so a customer workspace had no governed path at all. And decide took `approved_by` from the request body. On a demo pack that is a role name, on purpose. On a tenant workspace it let a requester sign as anyone, so "the approver is not the requester" checked a name the requester chose.

**Fix.** One resolver, `_serving_pack`, takes what `resolve.workspace_pack` finds and adds the org's accepted actions. On a tenant workspace decide signs with the session and nothing else, and refuses the requester on approve and on deny. The body field stays for demo packs. A third trap sat beside these: `POST /actions/{action}` would have taken `propose` and `accept` as action names, so the authoring router goes in first and both names are reserved.

## 34. Saving the store unlocked it

**Symptom.** None, in any test. A reviewer asked what happens when a request has a workspace's store open while another request's write is being persisted, and a worker's job then opened the same store and wrote to it. After that the audit log could not be read.

**Cause.** DuckDB keeps other processes out with a POSIX lock. The kernel drops every such lock a process holds on a file as soon as that process closes any descriptor for it. The persist read the store to hash and copy it, closed it, and unlocked it for the request that still had it open.

**Fix.** The copy runs in a small process of its own, which holds no lock to lose, and nothing opens a database just to see what it is. The test holds a store open, persists twice, and asks another process to write each time. The same review found that one timeout during a restore went back a generation for good, and that a deletion could be called done with a full copy left in the bucket. A timeout is now a 503, and the copy goes before the rows that let a deletion run again.
## 33. An approval that never woke the graph

**Symptom.** A change sat at Escalated after a real human approval. The card said approved, the run said
Approved, and the supervisor went straight back to waiting. Nothing reached the live models, which was safe,
and nothing ever would, which was not.

**Cause.** I resumed with `Command(resume=payload or {})`. LangGraph treats an empty resume value as no
resume at all, so the approval node ran `interrupt()` again from the top and paused. My settle node reads the
decision from the card store and ignores the payload, so I had made the payload empty on purpose. The
supervisor test that walks draft to observed went red on its first run.

**Fix.** The resume carries a fixed non-empty marker that nothing reads. The decision still comes only from
the card store, and promote checks the approver, the requester and the hash again, so a forged payload still
gets nowhere. A test resumes with a forged approval payload and stays at Escalated.

## Smaller ones

- A session-scoped Playwright broke four MCP and upload tests in other files. It keeps an event loop running on the main thread, so their `asyncio.run()` refused to start. Each file passed alone. The browser now lives only as long as its own module.
- A `month` column broke DuckDB parsing (reserved word). Renamed to `ym`.
- The ontology build took 7 seconds with row inserts. Arrow bulk inserts brought it to about 2.
- The audit hash check failed after a type round trip. Hashing a canonical JSON of the values fixed it.
- A LangGraph interrupt was logged as an error span. It's now an `interrupt` event, because pausing for a human is not a failure.
- The new link filter read customer emails as links. Scanning every string cell of every pack through the guardrail found it; no narration happened to carry one, so no eval would have. The bare domain pattern now skips anything after an `@`.
- My hosted entrypoint built the platform app straight, so it served without S5's hardening: no security headers, no origin guard, no login limit. S5 installs that in `cli._serve`, and a second road to uvicorn skipped it. `tests/test_hosted.py` now checks the headers and the origin guard on the hosted app.
- The first compose run could not pull MinIO. Docker Hub has dropped the repos and `dl.min.io` answers 410: the open-source project is archived with no security updates. The image pin looked fine in review and only a real pull found it. Compose now runs Versity's S3 gateway, and the bucket init uses our own image, so `mc` is gone too.
- The same CI job piped pytest into `tee` under `bash -e` with no pipefail, so failing tests would have read as green. The job now states `shell: bash`, which adds pipefail.
- Every real tenant run refused to start on the hosted lake. My guard read `org_id` off the pack, T2's `Pack` has no such field, and my tests used fakes that did. The guard failed closed, so no data went astray. A test now creates a workspace with T2's own code and runs it on the object store. The lake takes the org from the workspace folder, and any other folder shape still refuses.
- The refresh gate reworded a failure the wizard shows. It stops a run before the loader can say `the file has no column column_6`, and my words were different, so W1's test went red at rebase. The gate now uses the loader's words.
- X1 and I hit the same bug from two sides, so #26 is fixed for tenant runs. X1's strict xfail went red at rebase because my `_next_run_id` moves past a repeated second. I reverted that line to check, saw it xfail again, and took the marker off. Demo packs still use the one second id.
- My new drift routes answered "no such resource" past the gate, which is the gate's own words. The isolation sweep stopped it: if a route 404s everyone in those words, a broken gate looks like a working one. They now say why in their own words.
- My object store tests only passed on a fresh Postgres. Catalog names are fixed, so a second run found rows from the first, pointing at a bucket that no longer existed. CI always starts fresh and would never have shown it. Each test now gets a throwaway schema.
- My first default deny test crashed on `props->>'status' = 'OPEN'`. DuckDB tried to cast the whole props JSON to a number and raised a conversion error. Writing `(props->>'status') = 'OPEN'` fixed it.
- The insurance_policy Insured kept `match_key` unmasked, because I had called it a digest and moved on. It is an md5 of a birth date and four digits, which is small enough to brute force, and `agent:coverage-triage` could read it. The masking test went red once it asked for that field. `match_key` is now listed as sensitive with the other two.
- My first plan for org delete would have left a tenant behind on the hosted stack. A hosted lake's Iceberg catalog sits in the metadata store, in pyiceberg's own tables, keyed by a name holding the org id, under no `org_id` column. A list of known tables would never find it. So the delete and its test both read the live schema, and that test asserts the org's rows are there first, or it proves nothing.
- Any job kind you register is one a member can start through `POST /jobs`, which is member level and checks only the workspace. Registering `org_delete` would have let any member delete the org. Tests written first caught this: the job does nothing unless the owner route wrote the deleting mark, and export reads the caller's role itself. Check this whenever a new kind lands.
- An invite accepted while its org was being marked for deletion still wrote a member and a working session, because the accept had read the invite before the mark committed. A test that commits the mark at that exact moment went red on both stores. The accept now looks again under the org's lock.
- The wizard had drifted off nearly every route it calls, and 200 green tests said otherwise. `POST /jobs` 404ed the profile, `GET /uploads` did not exist, Map sent a body the real `POST /workspaces` refuses, the journey looked for the profile job under the wrong label, and `GET /ontology` 404ed every tenant workspace, so nobody could ever reach Ask. The suite's adapters stood in for routes that did not exist yet, then outlived them, and they were replacing the real ones. Its browser tests also skip in the CI job that has no browser. A new test walks the wizard against `ironwright platform` and `ironwright worker` as real processes with nothing stubbed, and it runs where a skip fails the job.
- The first run of a file whose header ends in a comma stopped on drift against its own spec. The profiler named the empty column `column_6`, the reader named it `col_6`, and the gate reported the difference as a missing column. Both now ask one function and leave that column out, and the proposal says why. A first run has no baseline, so it has nothing to drift from: a spec that does not fit the file now fails in the loader's words.
- The same split hit any `date`, `month` or `orderId` header: the draft said `date_` or `order_id` and bronze said `date` or `orderid`. A profiler test pinned the rename because a `month` column once broke DuckDB parsing, so I walked such a file to a cited answer before changing it. A delimited draft now carries the names bronze reads.
- The product review found the wizard dead at step 2 on a real server while its browser test was green. `_install_gaps` in the test swapped in the routes the wizard wanted, and `journey.py` walks the API without loading the console, so nothing ran the two together. That one is #22. The fix there has to delete the stand-ins, or it can come back.
- `make demo-check` failed every evening west of UTC. The script built tomorrow in local time, and a grant dies at the start of its date in UTC, so at 22:00 in Chicago the grant was already dead. CI runs in UTC and could never see it.
- A refused upload spent one of the day's 20. The door spends before the bytes arrive, which is right for the limit, and nothing gave it back when the file turned out to be a PDF.
- Every real customer dead ended at the ontology step, and every test passed. The fixtures shipped hand written silver SQL, so nothing in the suite ever walked from raw uploads to objects. The new journey test does it through the routes alone, with no SQL of ours in it, and it went red on the first line that wanted a draft.
- A draft taken as proposed could not run. The profile names an empty header `column_6` and the reader names it `col_6`, so the spec declared a column bronze never had. The wizard test always unticked that column by hand, and one test even asserted the failure as the expected behavior. F1 landed the same fix in the profiler and the reader, and that is the one I kept.
- My first key rule trusted the column the proposal had marked. In `item_id,note` with a repeated id, `note` is unique by luck, so the proposal marks it, and the draft upper cased the notes and kept every duplicate. Two tests on the keep-the-latest rule caught it, because they read `OLD` where they wanted `new`. A name that reads as the table's key now comes first, and a mark only overrides the draft when a human changed it.
- The wizard's `POST /workspaces` sent a body the real route does not take, and a stub in the onboarding test accepted it, so the test proved the stub. The stub is gone and the test now hits the real route.
- One of my own tests failed after the server took over the SQL: it dropped `status`, unticked the collapse and expected two rows for C-1002. With `status` gone those rows are exact copies, so one is right. The code was fine and the test was wrong.
- The wizard walk could test the wrong code. It starts the server outside the repo, so in a worktree that shares a venv, Python imported the editable install from the main checkout. That server had main's console, and the walk timed out waiting for a call this branch does make. A fix that only exists in a worktree could have looked just as broken, and a bug only on main could have looked like this branch's. A new test asks the started process where it imports from, and the walk now pins it to its own checkout.
- The refresh routes shipped owner only, and nobody saw it. A write missing from `WRITE_ROLES` needs owner, which is the right way to fail, and X5's tests all signed in as the owner. A role test written before the Sources screen went red for admin and member. A member can now upload a new version, and changing the spec or adding a dataset needs an admin.
- A renamed key passes the run and leaves silver with a null key. `update_source_spec` changes the source and not the models, so a silver model that selects `order_id` reads null for every row from the renamed file on. I ran it to check: `[(None, 'a'), (None, 'b')]`, evals green. The spec editor says so on screen before you save. Rewriting the model is not in this PR.
- `show me customer 1001` was refused as out of scope, not for its id. After stop words the question has one real word, and the router needs two, so resolving the id alone would have fixed nothing. The literal question over the real journey told me that before I wrote the fix. A bare lookup now has its own narrow rule: it names a type, it has no other real word, and the pack has exactly one read of one record of that type.
- Longest token first picked one record when a question named two. With short integer keys, `customer 1001 and 7` would have answered for 1001 with full confidence. A typed id now has to name exactly one object or it does not resolve, and two keys for one merged object still count as one.
- My first demo Ask would have written each asker's user id to the demo pack's traces, which every org can read. `_ontology` always traced to the pack's folder, and a span names the principal. The new test reads B's view of the traces after A asks, and the shared folder is searched for A's ids. A visitor on a demo pack now gets no trace there, and the ask log moves under their org.
- Two green branches made a red product. G2 moved `workspaces_tenant as wt` out of `platform_api.py` into a resolver, and G6 added a resolver that still calls `wt.`. Git merged them with keep-both conflicts and nothing textual left, and every governed route on a customer workspace answered 500 with a `NameError`. Each branch's own suite was green. The journey's `govern_action` step went red on the merge, the QA walk's first object read gave the traceback, and `ruff --select F821` catches it in a second. G2 also hides Approvals on tenant workspaces, which G6 needs, so `tests/test_console_actions.py` goes red only on the merge. A branch that touches `platform_api.py` should be tested on top of the other open ones before either lands (docs/review/2026-11-production-qa.md, QA-01 and QA-02).
- Fixing that merge turned up four more places where each branch was right alone. Governance listed no actions on a workspace that had them. Its dry run said deny to a member the action would let ask, because a tenant permit reads the role and the dry run had none. The export carried `policies.yaml` with a permit in it and left out `actions.yaml`, which says what the permit is for. The object page offered "escalate" on a denied action, and that route answered that the workspace has no actions. The dry run now looks the role up in the org and ignores one sent in the body.
- A reviewer who had not written the governed actions broke them with every test green. A member could store a result under `approval-43`, and the owner's approval of request 43 then replayed it: 200, `applied`, nothing changed. A member the policy refused could post the same request as an admin, and the refusal cleared the admin's from the inbox. Setting closed, open, closed answered `applied` three times and stopped at open, because the default key was the action and its params, forever. All three came from one engine that was right for agents replaying a batch and wrong for people clicking a button. On a tenant workspace a caller's key now belongs to that caller, that action and those params, and only a signed denial settles a request.
- A pipeline run threw away what people had approved. The build clears objects and makes them again from the files, so an approved status went back to its old value while the audit log still said applied. The build now puts applied changes back, as new versions under whoever asked. A person's change wins over the file for that one property until another action changes it. My first two tries worked out where each change belonged from tables the build itself clears. A renamed type lost the change, and a changed key put it on a different record, because ticket 2 and queue number 2 hash to the same id. An action now records the source, the key column and the key when it is applied. A change with no single place to go is counted in the run log and never guessed.
- `returns.csv` makes a type called `Return`, and `len(return) > 0` does not parse, so its actions were accepted and then refused every time. `Role` hid the caller's role from the permit. The object now gets another name in the expression when its own is taken.
- 13 of 15 console views told a customer `no workspace named acme-sales` beside the selector naming it (F-03). Each route had its own `_pack`, and only Ask knew about tenant workspaces. They now go through `ironwright/resolve.py`. A plain swap would have gone wrong in three ways, and a test caught each one: Sources would have returned the absolute path of the upload, governance read generated policy by bare name, which another org's folder could answer, and the BI mirror, the engine check and the trace export would have copied tenant tables off the org's storage. Sources now answers a projection, governance reads only the workspace's own rules, and the three copies refuse. The org, org policy and delete routes found that same folder by bare name, and a test that planted one got it back with a 200. They now refuse a tenant slug in their own words.
- My browser walk passed the Ontology view while its route still answered 404. `wait_for_load_state("networkidle")` fires once per page load, so on a single page app it returned before the view's fetches landed, and every check ran on an idle page. A strict xfail going green is what showed it. The walk now counts requests in flight and waits for half a second of quiet, and I proved it by putting Audit back on the old lookup and watching it go red.
- My first durable state build would have quietly stopped saving every real workspace. The manifest took each path part through `FILE_NAME`, which refuses a leading dot, and a tenant workspace holds `.source_versions.lock` and `.ironwright-tenant-workspace`. Every persist after the first workspace failed, logged one line, and the request still answered 200. My unit tests used plain names. The journey test caught it by comparing the files on disk with the files in the manifest. A path part may now start with one dot, and `.` and `..` still never match.
- A write that landed on a fresh disk before the first hydrate would have been thrown away. Hydrate swapped the downloaded folder over whatever was there. On a disk with no marker, anything already in the folder was written after the restart, so it is newer than the snapshot. A test that writes before persisting on a wiped disk went red, and local files now win the overlay.
- `forget` left keys behind on S3. pyarrow writes an empty marker object for a prefix when it deletes the last key under it, so a deleted org kept `tenants/<org_id>/` and `blobs/` as empty objects. The file store test could not see this. The test against a real S3 server did. `forget` now drops the prefix itself as well.
- My first demo door sent every viewer past the setup tour, because a viewer cannot upload anything. Two existing tests went red: an invited viewer is meant to get the tour and land on Ask. The skip is now for the demo seat only, which the server marks.
- My first start command for the Cloudflare container would never have run. `cmd &; next` is a bash syntax error, and a bare `wait -n` also returns when the demo pack build finishes, which would have restarted the container a minute after every boot. I caught both while writing a test that runs the command with stub processes. It now waits on the API and the worker by pid. The test needs bash 5, which macOS does not ship, so it runs in CI.
- The console would have looped behind coconutlabs.org. Next.js strips a trailing slash with a 308 before it rewrites, and the app sends `/console` back to `/console/`. I found it reading the site's `next.config.ts` before writing any code, not through a test. The app now serves the console page at `/console` too, a `<base href>` keeps its relative assets right either way, and the prefix walk's proxy strips slashes the way Next does so a regression goes red.
- Org delete resume crashed with `'Engine' object is not callable`. I imported the auth tables as `store` in `service.py`, and `resume_deletion` already takes a job store argument by that name, so `store.engine()` meant the job store. `test_a_delete_that_fails_keeps_the_rows_and_can_be_resumed` caught it. The import is now `sec`.
- The local mailbox kept an org after its delete. Invites name the org, and mail goes to its people, so `outbox/mail.jsonl` still held both, and `test_nothing_of_the_org_remains_but_one_tombstone` found them. The delete now takes those lines out before the rows go. Mail a hosted provider already sent is out of our hands, and the runbook should say so.
- A wrong MFA code would never have locked anyone. My first login cleared the failure count as soon as the password was right, so a guess at the code started from zero each time. The test that drives ten wrong codes through two tickets was written first and went red. The count now clears only once the code is in.
- A dead session could not clear its own cookie. Logout went through the gate, the gate answered 401 for a session the org delete had already ended, and the cookie stayed in the browser. The console delete test saw it. Logout is now a door: it clears the cookie for anyone, and a live cookie session still needs its CSRF token.
- A member of an org that requires two-step sign in landed on the normal console and saw a wall of 403s. The server refused correctly, but the login answer did not say why, so the console never knew to show the set-up screen. The Playwright test for that flow caught it. Every session answer now carries `mfa_setup_required`.
- Six rate limit tests went red after the per email lock landed, and the code was right. They sent ten wrong passwords for one email to prove the per IP limit, and the email lock answered 429 first. They now use a new email each time, so each test proves the one limit it names.
- Switching orgs reset the 12 hour cap. A switch opens a new session, and I gave it a fresh sign in time, so anyone in two orgs could stay signed in for good by switching every 11 hours. A review read caught it. The new test switches at hour 11 and is refused at hour 12, and it goes red if the switch stops carrying the sign in time.
- Recovery codes signed you in and then could not help. Turning two-step off or getting new codes took only a current code, so a lost phone with a drawer of recovery codes was still a locked account, and in an org that requires it there was no way out. A recovery code now works there too, and moving to a new phone keeps the old secret until the new one is confirmed.
- A reset request for a known email waited on the mail provider and one for a stranger did not, so the time told you which was which. The provider call now runs off the request thread. The test holds the provider open and goes red if the answer waits for it.
- A sign in ticket from before a lock could still finish after it. The code step now checks the lock, and a reset burns any waiting ticket.
- The console asked `/auth/me` on load to learn whether its cookie was alive, and a signed out page logged a 401 every time. The wizard walk refuses any 4xx it did not expect, and it went red. `/auth/status` now says whether the cookie is a session, as a door that never answers 401.
- The auth work and the Cloudflare kit were each green, and together a sign in at the root of the workers.dev host would have done nothing. The cookie's Path was always the base path, and the app also answers at its root, where a browser never sends that cookie back. The Path now follows the way the request came in.
- The demo door answered a token and set no cookie. The console keeps no token any more, so "Try the demo" would have shown the console and then the door again. Its sweep also left a visitor's rows in the new auth tables. Four tests hold the door to the new rules.
- An API token takes its own way through `ctx()`, and the merge would have left it without the snapshot. After a restart, a script that called first would have found an org with nothing in it.
- HSTS said `includeSubDomains`. The hosted app lives under a path of coconutlabs.org, so one visit would have set that rule for every subdomain of the site. The kit's test already forbade it at the edge, and the app sent it from inside.
- #54: behind a proxy, ten wrong passwords from one person used up everyone's sign-in tries. The app now takes the client address from one header that the operator names, and the Worker writes its own over whatever the client sent. A bad header counts under the proxy again, so a mistake makes the limit tighter. Through coconutlabs.org the Worker still sees Vercel, and the runbook says what is missing.
- #53: every read opened the ontology store, and opening it replaced two macros, which writes the catalog. Twelve threads opening one store failed 144 times out of 240. Opening a store that exists now writes nothing, and a test compares the file's bytes.
- The reviewer of that merge found what no test on either side could. An org delete ended every session and left the API tokens alive, and one of them could cancel the delete job, with nobody left in the org to ask again. My own test missed it because it ran the job inline. The tokens now go in the same transaction as the sessions, and the new test runs with a real queue.
- "Require two-step sign in" asked about the session's org. `/orgs/{slug}` routes serve any org you are in, so an admin with no second factor could read and export a strict org from a session in a lax one. The gate now asks about the org in the path, and a sweep over every such route holds it there.
- Two token scopes did nothing after the merge, because every generated rule permits `user:*`. My test accepted "refused" as an answer, so it stayed green. Ask now works for a token. Asking for an action still needs a permit written for tokens, never runs without an approval, and whoever made the token cannot give that approval.
- Browser tests failed on a blank page, a different few in each full run, and I blamed the font host first. The request log had the answer: the console page was a 404. Each browser test file rebuilds `console/dist`, and I ran four test workers on one checkout, so one emptied the folder while another loaded it. CI runs one worker and does not have this. Run those files one at a time, or give each worker its own checkout.
- Looking for that turned up a real one. The console asked Google for its fonts in the page head, and with that request held open nothing drew at all. The fonts now load after the page.
- The console showed the sign-in page before the server had cleared the cookie, so a quick reload was still signed in. A full run caught it once. The page now waits for that answer. The same run showed that a test for "breached" could pass on the hint beside the field, so it now looks at the error.
- The gold contract example in `docs/agentic-bridge.md` does not load as written. YAML splits `{name: limit_amount, type: decimal(14,2)}` at the comma into `type: decimal(14` and a bare key `2)`, so my validator refused it for an unknown field `2)`. The first test on the doc's own example caught it. The workspace contract already had this bug and a fix, so `gold.py` reuses `_rejoin_decimal`. The example also masks `adjuster_email`, which no table in it declares, and its fact has no `policy_no` to join `dim_policy`. The validator refuses the first and the bridge reports the second as a mart join gap. Both are under Contract asks on the B1 PR.
- My first bridge routes answered the gate's own "no such resource" for a generated organization's name, because `wt._existing` only knows uploaded workspaces. The isolation sweep's positive control went red: A was stopped at A's own gate. A name that passed the gate and is not an uploaded workspace now shows an empty board, and a missing card says "no such card".
- My compliance check and the card's masking went by column name only. `select holder as owner_label` passed compliance and put real names on the approval card, and the Map step's renames would do the same in normal use. A test that aliases the holder went red on both. A column now counts as PII when its values are raw PII values from bronze, whatever it is called.
- The bridge store read the last audit row and then appended, with no lock. Six threads writing at once broke the chain, and eight admins deciding one card at once left more than one decision line. A folder lock (a thread lock plus an flock) now covers the audit append, every transition, the card, the decision and promote.
- The decide route recorded the decision before building what resumes the run. With the silver draft gone, the card read approved and the run sat at Approved with no route that could wake it. The route now builds the supervisor first, and a test deletes the draft and finds the card undecided.
- A gold mart could not stage: the sandbox only knew `bronze_<name>`, and gold reads `silver_<table>`. The live models of the layers below now run first on the same sample, and a test takes a mart from draft to promoted over silver it just promoted.
- #56: the console kept its view in React state, so Back left the console and no view had a link. The view now lives in the address, after the `#`, so it works under any prefix and the server never sees it. Two things nearly went wrong. A bare `#x` in `pushState` resolves against `<base href>`, and behind coconutlabs.org that is not the page's own address, so I write the path out. And a wizard step that ends after you left used to do nothing. With real addresses it would have pulled you back to the wizard, so a step only moves on while the wizard is still open.
- Two tests set the remembered view and reloaded. The address now wins over what the browser remembers, so they open the bare address instead. What they check is the same.
- The console's browser tests skip in CI's `test` job, because it has no browser, and nothing said so. The `demo` job runs them now, and a skip there is red.
- The gold contract and the promotion gate were each green on their own, against an older main. The review of the gold contract sent it hostile YAML. My error messages quoted the bad value back, and 351 bytes of nested aliases became a 52 MB error text, in a process every org shares. A contract now takes no aliases, has a bound on depth and size before anything reads it, and an error never quotes more than 60 characters.
- The size cap measured what came in and not what was saved. 16 KB in became a 2.1 MB file that the next read refused. The cap now holds for the saved text, and columns have a limit too, because every mart multiplies them on a route a viewer can call.
- "No contract yet" was a 404, so every new workspace opened the Gold screen on a refused call. It is an answer now. A read token could also ask for narration on that route and spend the org's model budget, so only a person can.
- The promotion gate's own tests were green, and the review still found approved changes that could never ship and shipped changes that did not stay. With no permit, or a full disk, the approval was recorded first and the promotion failed after it. No route could wake that run, and its card said "already decided". The gate now asks everything that could refuse before it spends an approval, an approved card can be tried again, and a layer's models swap all together or not at all.
- A redraft renumbers its files. The gate wrote `01_policies.sql` beside the live `02_policies.sql`, both built `silver.policies`, and the raw one ran last. The board said "observed" and the names were back in clear. It now replaces by table.
- The Map step could write over models a person had approved, with no card. Once something is approved, that step keeps the choices and a new run carries them. A card made before the live models changed is refused too, because the person approved a diff against models that are gone.
- Personal data was tagged by column name and by value. Rename `dob` to `born`, let the draft cast it to a date, and neither matched. The tag now follows the rename.
- My tests used `monkeypatch.undo()` to end a fake disk error. That also undid the fixture's data folder, so the board looked empty and I nearly blamed the gate. A scoped patch does not do that.
- The second review of the gate found that my rollback needed the disk space whose absence had caused it, so a disk that stays full left one model new and one old. The new files are now written beside the models first, and after that there are only renames. It also found an approved run that nobody could finish or refuse, so a person can now take back an approval that never went live. That is a new arrow in the contract.
- I tagged personal data by column name for the whole workspace. A customer's `name` made a product's `name` a hash too. A tag can now belong to one table.
- The third review found the last one: a promotion that died after its write, then a rewrite by hand, then a retry that trusted the old key and called the raw model observed. A key says that something happened once. It does not say what is live now, so the retry looks.
- No customer could finish a promotion. The policy denies by default, and no screen or route could write the permit, so every approval was refused. My browser test hid it: it wrote `policies.yaml` by hand, and its first lines said so. An admin now gives the permit on the Run board, and the test uses the button. It writes one exact rule, takes back only that rule, and leaves every other rule as it was. Comments in a hand-written `policies.yaml` do not survive the save, as with an accepted action.
- An admin could change the choices in the Map step, reject the waiting card, and approve the redraft made from their own choices. The requester had never seen them, so one person had decided alone. The run now remembers which choices it was asked with, and whoever changed them later cannot approve. If they ask for a new run themselves, the other admin can, so two admins are never stuck.
- `test_two_admins_deciding_at_once_settle_one_decision` failed 5 times out of 12, and the code was right. Taking back an approval that is not live yet became legal in the second review, and the test still expected exactly one decision. It now names the two orders that can happen.
- My first fix for that hole watched the Map step only. The review changed a source's columns, uploaded a new version and queued a redraft, each time as the same admin, and approved the result alone. The run now keeps a fingerprint of everything a draft is made from. If it differs, whoever changed it cannot approve, and if no name is on the change, nobody can.
- The second review got past that too: the redraft was queued with the admin's own API token, and a run asked for between "note the name" and "change the file" took the change as already seen. A token now counts as whoever made it. The name and the change happen under one lock, a refused change names nobody, and an unseen change is marked unknown even when a later one has a name.
- "Add another dataset" wrote its silver SQL straight into the live folder, also after a person had approved what was there. The console's own SQL for it only casts types, so a file with names in it put them into silver in clear, with no card. Once anything is promoted, that route now adds the source, writes no SQL in any layer, and queues the draft that the next run carries to a card. Gold counts too, because gold SQL can read bronze.
- The review of that fix found that the queued draft also changed tables a person had approved. A redraft profiled each file alone, and a column like `site` is a key only because two files share it. So a new, unrelated file took the upper casing off both ends, two rows fell out of a join, and all six gates passed. A redraft now profiles the files together, and adding a source drafts only that source.
- That was half right. A new file can be what makes an old column a key. Drafting only the new end upper cased one side, and a join of 100 rows gave none. The new source is now drafted with every source it joins, so the card shows both ends.
- One admin could still put masked names live, with no SQL at all. An approved model masks `full_name` by its name, and a source's layout decides which bytes get that name. Swap two fields and the same SQL reads names into `town`. An approval now signs how each file is read as well as the SQL. A run refuses a source that is read another way, and the card shows the move. I compare with what was approved and not with the last layout, because a drop and a later add each look harmless next to the step before. The run also keeps the models it was checked with, or a promotion halfway would pair new SQL with a file read the old way.
- The review of that fix got raw values live four more ways. Whoever moved the names could approve the move when another admin asked for the card. A stopped bronze write left old rows in place, and the new SQL ran over them. A promotion that died right after its write had new SQL live with the old reading on record. And a lost ledger row counted as "never approved". The draft now keeps who moved what, each load keeps how it was read, and anything live without a reading on record holds its source. A workspace promoted before this change needs one new card, and it says why.
- The second review of it used an old card. Its SQL was the same as the live SQL, so nothing looked stale, and approving it brought back a reading that a later approval had replaced. A card now remembers which reading was approved when it was made, as it does for the SQL, and the promotion asks again.
- That covers the layout and not the file. A new extract whose own header line names the wrong columns, or whose columns moved while the layout stayed, still loads. No layout check can see that. It needs a check on the values themselves, and I have not built one.
- When an old system refused a write, the worker put edited objects back and left a created one standing. In the retail demo, store 0108 refuses a shelf check, and the platform kept an open store task that no store ever got, under an audit row that said "compensated". The created object and its links now go, its history keeps both versions, and the audit row names what was taken back. The site lane saw it while reading a real run. No test looked at a created object after a refusal. The review of the fix found that the same request sent again still heard "applied", with the id of the removed task. It now hears of the refusal.
- I walked the README as a stranger, in a container with no Python. The first command, `uv sync`, ended in a C compiler error. uv takes the newest Python it may, 3.15 is out, and some dependencies have no wheels for it. CI only installs 3.12, so it stayed green. The project now says below 3.15.
- The same walk ended in a wall of PASS lines and never showed a decision. `ironwright demo` runs one company and tells one case in plain words. A test compares the picture of it in the README with what the command prints, so the picture cannot go stale.
- On a fresh clone, "Explore a demo instead" led to an empty page that cannot be run by its reader. It now says that nobody has made that company on this server yet, and the command that makes all five. I first keyed that on the L1 badge, which a company with a failed check also wears. It asks for the ground truth file instead.
- A date column in five formats said only that "some values fit no narrower type". The profile now says how many values are dates and in how many formats, and the same for money and plain numbers. Saying it was the small half. Picking `date` on Map ran a plain cast, which reads one format, so the values it had just counted became null. `$1,200.50` had the same fate. The cast now uses what the profile saw.
- The review of that found my price tag was false. Map said "those 7 become null" and silver held `1250` for `€12,50`, because the cast drops every comma and the count did not. The count and the cast now share one pattern, and a test picks each type on a column of odd values and compares the two numbers. It found one more: DuckDB reads the word `epoch` as a date. Casts I propose myself had the same hole and got the same fix. A draft kept from before keeps its SQL, because a person may have approved it.
- `Ünït Prïce €` is `n_t_pr_ce` in bronze, because letters outside a to z are dropped. My first fix changed that name in the reader. The review then added a second column, `Grosse`, to a file with `Größe`, and the workspace went on green with the wrong column under the old name. A bronze name must not depend on the headers around it. So bronze keeps its names, and Map proposes `unit_price` as the name in silver.
- The proposed name made two old gaps common. A rename whose column later left the file blocked every new draft, and drift did not follow `"pr_ce" as "price"`, because it knew only names without quotes. It said that nothing in the ontology was touched. Both are fixed.
- A file with only a header was read as one row of data. The first try missed a header with a trailer under it, which is what an empty nightly export looks like. The second refused a store called Total Wine.
- The server refused a viewer's writes from the start, and the screens offered them anyway. Views already hide their writes on a demo, so a viewer now gets a workspace marked read only, and one line covers all of them. The demo's note said "read it and Ask it". A viewer may not ask, so it was wrong for everyone who came in by the demo door. I kept the rule and changed the words: a question spends the org's tokens, and the demo door is open to anyone.
- After `uvx`, the demo ended with `ironwright trace ...` as the next thing to type, and the shell answered "command not found". uvx puts the command on PATH for one run and then forgets it. The README said to install first, and the screen did not, and a stranger reads the screen. The demo now prints the line that works for the way it was started, with the address it was installed from.
- Every failed job logged `JobError`, so drift, a broken file and bad SQL looked the same to whoever runs the server. The message cannot go in the log, because a parser error can quote a cell. The line and a metric now carry a code from a closed list. The code comes from the exception's type and what it was raised from, never from its text.
- The claims demo paid 17 of its 40 claims with no person, up to $5,000 each, while the demo script said that anything irreversible stops for a human. Policy had a limit, so no check was red. A claims manager now approves each payment, and the $5,000 limit stays on what the agent may ask for. The other things an agent does alone are now a list with a reason for each, and a test fails when an action is on neither side. Rushing a shipment for up to $500 is still on that list. The films were rendered before this, so the insurance film shows one safety check less.
- A fixed width file whose fields touch could only be loaded wrong. An amount of ten digits and a date of eight read as one number, and Map could rename that column but not cut it. A person can now set the fields on Map, by position, with the real lines above them. The fields go to the profile job and everything after it is made again from them, so I did not need a second way to build a draft. Two things came with it. A later draft profiled the file again and guessed again, so it now reads the fields the workspace has. And a page opened before the fields changed could create a workspace from one set of fields with SQL made from the other, so that is refused.
- The review of that found silver losing rows. The profile leaves out lines of another length, a column looked unique in what was left, and silver keeps one row per key. A file with its trailing blanks trimmed went from 11 payments to 7, and the screen said "unique and never empty". The run always read those lines. My first fix padded every line to the longest one, so one line of a million characters took the worker's memory. A key I propose now has to hold in every record of the file, in a CSV too. A key a person marks is still theirs to choose.
- My test that the job refuses bad fields never reached the job. It posted to a name that answers 404 and checked only `if` the answer was 200. The review took the check out of the job, and the test stayed green.
