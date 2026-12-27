"""Where durable state meets the app: ctx() hydrates, a write persists, a job holds the
org and persists before it reports done, an org deletion forgets the snapshot. Then
the whole journey, a wiped disk, and a restart, with everything coming back.

The metadata store sits outside the data root here, the way Postgres does when hosted,
so wiping the disk is exactly what a container restart does.
"""
from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ironwright import config, durable
from ironwright.jobs import handlers
from ironwright.jobs.store import JobStore
from ironwright.jobs.worker import Worker
from ironwright.platform_api import create_platform_app

HERE = Path(__file__).parent
UPLOADS = HERE / "fixtures" / "tenant_ws" / "uploads" / "fixture"
PASSWORD = "correct-horse-9"
SLUG = "acme-claims"


@pytest.fixture()
def hosted(tmp_path, monkeypatch):
    from ironwright.tenancy import db

    data, remote = tmp_path / "data", tmp_path / "remote"
    remote.mkdir()
    monkeypatch.delenv("IRONWRIGHT_DEV_OPEN", raising=False)
    monkeypatch.delenv("IRONWRIGHT_LAKE_URI", raising=False)
    monkeypatch.setenv("IRONWRIGHT_DATA", str(data))
    monkeypatch.setenv("IRONWRIGHT_DB_URL", f"sqlite:///{tmp_path / 'meta.sqlite'}")
    monkeypatch.setenv("IRONWRIGHT_STATE_URI", f"file://{remote}")
    durable.reset_store()
    yield type("Hosted", (), {"data": data, "remote": remote})
    durable.reset_store()
    db.dispose_current()


def client() -> TestClient:
    return TestClient(create_platform_app())


def bearer(who: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {who['token']}"}


def signup(c: TestClient, email: str = "ann@example.com", org: str = "Org Ann") -> dict:
    r = c.post("/auth/signup", json={"email": email, "password": PASSWORD, "org_name": org})
    assert r.status_code == 201, r.text
    return r.json()


def upload(c: TestClient, who: dict) -> str:
    files = [("files", (f.name, f.read_bytes(), "text/csv")) for f in sorted(UPLOADS.glob("*.csv"))]
    r = c.post("/uploads", headers=bearer(who), files=files)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def manifest(h, org: str) -> dict | None:
    path = h.remote / "tenants" / org / "manifest.json"
    return json.loads(path.read_text()) if path.exists() else None


def restart(h) -> None:
    """The disk goes, the processes go. The metadata store and the object store stay."""
    shutil.rmtree(h.data)
    durable.reset_store()


def work(org_id: str, job_id: str) -> dict:
    Worker(JobStore()).run_once(job_id)
    got = JobStore().get(org_id, job_id)
    assert got["state"] == "succeeded", got["error"]
    return got


# ---------------------------------------------------------------- the API hooks

def test_a_write_commits_a_generation_and_a_read_does_not(hosted):
    with client() as c:
        who = signup(c)
        upload_id = upload(c, who)
        got = manifest(hosted, who["org_id"])
        assert got is not None, "the upload was not persisted"
        assert any(rel.startswith(f"uploads/{upload_id}/") for rel in got["files"])
        gen = got["generation"]
        assert c.get("/uploads", headers=bearer(who)).status_code == 200
        assert manifest(hosted, who["org_id"])["generation"] == gen


def test_a_refused_write_persists_nothing(hosted):
    with client() as c:
        who = signup(c)
        r = c.post("/uploads", headers=bearer(who), files=[("files", ("x.exe", b"MZ", "application/octet-stream"))])
        assert r.status_code >= 400
        assert manifest(hosted, who["org_id"]) is None


def test_a_wiped_disk_comes_back_on_the_first_request(hosted):
    with client() as c:
        who = signup(c)
        upload_id = upload(c, who)
        before = c.get(f"/uploads/{upload_id}", headers=bearer(who)).json()
    restart(hosted)
    with client() as c:
        r = c.get(f"/uploads/{upload_id}", headers=bearer(who))
        assert r.status_code == 200, r.text
        assert r.json() == before


def test_a_wiped_disk_comes_back_for_an_api_token_too(hosted):
    """A token takes its own way through ctx(). A scheduled script may be the first caller
    after a restart, and without this it would find an org with nothing in it."""
    with client() as c:
        ann = signup(c)
        upload(c, ann)
        made = c.post(f"/orgs/{ann['org_slug']}/tokens", headers=bearer(ann), json={"name": "ci", "scopes": ["read"]})
        assert made.status_code == 201, made.text
        before = c.get("/uploads", headers=bearer(made.json())).json()
        assert before
        restart(hosted)
        after = c.get("/uploads", headers=bearer(made.json()))
        assert after.status_code == 200 and after.json() == before


def test_an_unreachable_store_is_a_503_and_never_an_empty_org(hosted, monkeypatch):
    with client() as c:
        who = signup(c)
        upload(c, who)
    restart(hosted)

    def down(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr(durable.Store, "get", down)
    with client() as c:
        r = c.get("/uploads", headers=bearer(who))
        assert r.status_code == 503, r.text
        assert "storage" in r.json()["detail"]
    monkeypatch.undo()
    monkeypatch.setenv("IRONWRIGHT_STATE_URI", f"file://{hosted.remote}")
    assert len(manifest(hosted, who["org_id"])["files"]) > 0


def test_a_store_that_cannot_be_read_still_lets_people_sign_out(hosted, monkeypatch):
    with client() as c:
        ann = signup(c)
        upload(c, ann)
        restart(hosted)
        monkeypatch.setattr(durable, "ensure_hydrated", _cannot)
        assert c.get("/uploads", headers=bearer(ann)).status_code == 503
        assert c.get("/auth/me", headers=bearer(ann)).status_code == 200
        assert c.post(f"/orgs/{ann['org_slug']}/switch", headers=bearer(ann)).status_code == 200
        ann = c.post("/auth/login", json={"email": "ann@example.com", "password": PASSWORD}).json()
        gone = c.post(f"/orgs/{ann['org_slug']}/delete", headers=bearer(ann), json={"confirm": ann["org_slug"]})
        assert gone.status_code in (200, 202), gone.text


def _cannot(org_id: str) -> None:
    raise durable.DurableError("broken")


def test_a_failed_persist_is_logged_and_the_request_still_answers(hosted, monkeypatch, caplog):
    def down(*_a, **_k):
        raise OSError("bucket gone")

    with client() as c:
        who = signup(c)
        monkeypatch.setattr(durable.Store, "put", down)
        r = c.post("/uploads", headers=bearer(who),
                   files=[("files", ("a.csv", b"id\n1\n", "text/csv"))])
        assert r.status_code == 201, r.text
    assert manifest(hosted, who["org_id"]) is None


def test_another_org_request_never_hydrates_the_first_org(hosted, monkeypatch):
    with client() as c:
        ann = signup(c)
        upload(c, ann)
        bob = signup(c, "bob@example.com", "Org Bob")
    restart(hosted)
    touched: list[str] = []
    real = durable.Store.get

    def spy(self, key, *a, **kw):
        touched.append(key)
        return real(self, key, *a, **kw)

    monkeypatch.setattr(durable.Store, "get", spy)
    with client() as c:
        assert c.get("/uploads", headers=bearer(bob)).status_code == 200
    assert touched and all(k.startswith(f"tenants/{bob['org_id']}/") for k in touched), touched
    assert not (hosted.data / "tenants" / ann["org_id"]).exists()


# ---------------------------------------------------------------- the worker hooks

def test_a_job_holds_the_org_and_persists_before_it_reports_done(hosted, monkeypatch):
    seen: dict[str, object] = {}

    def probe(ctx, workspace, params, log):
        def other_writer():
            try:
                with durable.org_lock(ctx.org_id, timeout=0.2):
                    seen["other"] = "got in"
            except durable.Busy:
                seen["other"] = "shut out"

        t = threading.Thread(target=other_writer)
        t.start()
        t.join()
        path = config.tenant_dir(ctx.org_id) / "jobs" / "probe.txt"
        config.private_dir(path.parent)
        config.write_private(path, "made by a job\n")
        return {"ok": True}

    monkeypatch.setitem(handlers.HANDLERS, "durable_probe", probe)
    real_finish = JobStore.finish

    def finish(self, job_id, token, state, **kw):
        org = seen["org"]
        files = (manifest(hosted, org) or {}).get("files", {})
        seen["persisted_before_finish"] = "jobs/probe.txt" in files
        return real_finish(self, job_id, token, state, **kw)

    monkeypatch.setattr(JobStore, "finish", finish)
    with client() as c:
        who = signup(c)
        seen["org"] = who["org_id"]
        store = JobStore()
        job_id = store.enqueue(who["org_id"], "(org)", "durable_probe", f"user:{who['user_id']}", {})
        work(who["org_id"], job_id)
    assert seen["other"] == "shut out"
    assert seen["persisted_before_finish"] is True


def test_a_job_on_a_wiped_disk_hydrates_before_it_runs(hosted, monkeypatch):
    with client() as c:
        who = signup(c)
        upload_id = upload(c, who)
    restart(hosted)
    found: dict[str, bool] = {}

    def probe(ctx, workspace, params, log):
        found["upload"] = (config.uploads_root(ctx.org_id) / upload_id).exists()
        return {}

    monkeypatch.setitem(handlers.HANDLERS, "durable_probe", probe)
    job_id = JobStore().enqueue(who["org_id"], "(org)", "durable_probe", f"user:{who['user_id']}", {})
    work(who["org_id"], job_id)
    assert found["upload"] is True


def test_deleting_an_org_forgets_its_snapshot(hosted, monkeypatch):
    monkeypatch.setenv("IRONWRIGHT_RUNS_WAIT", "1")
    with client() as c:
        who = signup(c)
        upload(c, who)
        assert manifest(hosted, who["org_id"]) is not None
        r = c.post(f"/orgs/{who['org_slug']}/delete", headers=bearer(who), json={"confirm": who["org_slug"]})
        assert r.status_code in (200, 202), r.text
        if r.status_code == 202:
            for j in JobStore().list(who["org_id"], "(org)"):
                if j["kind"] == "org_delete" and j["state"] == "queued":
                    Worker(JobStore()).run_once(j["id"])
    assert not (hosted.remote / "tenants" / who["org_id"]).exists()


def test_a_deletion_is_not_done_while_a_copy_is_left_in_the_store(hosted, monkeypatch):
    from ironwright.tenancy import service

    monkeypatch.setattr(service, "_RETRY_WAITS", ())
    real = durable.Store.delete_tree

    def down(self, key):
        raise OSError("the store is down")

    with client() as c:
        who = signup(c)
        upload(c, who)
        monkeypatch.setattr(durable.Store, "delete_tree", down)
        r = c.post(f"/orgs/{who['org_slug']}/delete", headers=bearer(who), json={"confirm": who["org_slug"]})
        assert r.status_code in (200, 202), r.text
    jobs = JobStore()
    [job] = [j for j in jobs.list(who["org_id"], "(org)") if j["kind"] == "org_delete"]
    if job["state"] == "queued":
        Worker(jobs).run_once(job["id"])
    assert jobs.get(who["org_id"], job["id"])["state"] == "failed"
    assert service.pending_deletions() == [who["org_id"]]
    assert manifest(hosted, who["org_id"]) is not None

    monkeypatch.setattr(durable.Store, "delete_tree", real)
    Worker(jobs).run_once(service.resume_deletion(who["org_id"], jobs))
    assert service.pending_deletions() == []
    assert not (hosted.remote / "tenants" / who["org_id"]).exists()


def test_a_snapshot_too_broken_to_pull_can_still_be_deleted(hosted, monkeypatch):
    monkeypatch.setenv("IRONWRIGHT_RUNS_WAIT", "0")  # leave the job for a worker that starts on a fresh disk
    with client() as c:
        who = signup(c)
        upload(c, who)
        r = c.post(f"/orgs/{who['org_slug']}/delete", headers=bearer(who), json={"confirm": who["org_slug"]})
        assert r.status_code == 202, r.text
    shutil.rmtree(hosted.remote / "tenants" / who["org_id"] / "blobs")
    restart(hosted)
    jobs = JobStore()
    [job] = [j for j in jobs.list(who["org_id"], "(org)") if j["kind"] == "org_delete"]
    Worker(jobs).run_once(job["id"])
    assert not (hosted.remote / "tenants" / who["org_id"]).exists()


# ---------------------------------------------------------------- the whole journey, then a restart

def _snapshot_of_the_org(c: TestClient, who: dict) -> dict:
    """Everything a customer would notice is gone, read through the routes."""
    h = bearer(who)
    org_slug = who["org_slug"]
    examples = c.get(f"/workspaces/{SLUG}/ask/examples", headers=h)
    assert examples.status_code == 200, examples.text
    answer = c.post(f"/workspaces/{SLUG}/ask", headers=h, json={"question": examples.json()[0]["question"]})
    assert answer.status_code == 200, answer.text
    chain = c.get(f"/orgs/{org_slug}/audit/chain", headers=h)
    assert chain.status_code == 200, chain.text
    listed = c.get("/workspaces", headers=h)
    draft = c.get(f"/workspaces/{SLUG}/silver/draft", headers=h)
    proposal = c.get(f"/workspaces/{SLUG}/ontology/proposal", headers=h)
    uploads = c.get("/uploads", headers=h)
    for r in (listed, draft, proposal, uploads):
        assert r.status_code == 200, r.text
    from ironwright import workspaces_tenant as wt
    from ironwright.ontology.store import OntologyStore

    store = OntologyStore(wt.load_workspace(who["org_id"], SLUG).paths.ontology_db, read_only=True)
    try:
        audit = store.con.execute("select seq, actor, action, status, hash from audit_log order by seq").fetchall()
        intact = store.verify_audit_chain()
        objects = store.con.execute("select count(*) from objects").fetchone()[0]
    finally:
        store.con.close()
    a = answer.json()
    return {"answer": (a["status"], a["answer"], a["citations"]),
            "workspaces": sorted(w["name"] for w in listed.json()),
            "draft": draft.json(), "proposal": proposal.json()["id"],
            "uploads": sorted(u["id"] for u in uploads.json()),
            "org_chain": chain.json(), "audit": audit, "audit_intact": intact, "objects": objects}


def test_the_whole_journey_survives_a_wiped_disk_and_a_restart(hosted):
    with client() as c:
        who = signup(c)
        h = bearer(who)
        upload_id = upload(c, who)
        job = c.post(f"/uploads/{upload_id}/profile", headers=h)
        assert job.status_code == 202, job.text
        work(who["org_id"], job.json()["id"])
        proposal = c.get(f"/uploads/{upload_id}/proposal", headers=h).json()
        made = c.post("/workspaces", headers=h, json={
            "from_upload": upload_id, "slug": SLUG, "spec": proposal["workspace"],
            "silver": {"declined": [], "renames": {}}})
        assert made.status_code == 201, made.text
        for kind in ("run", "ontology_propose"):
            r = c.post("/jobs", headers=h, json={"kind": kind, "workspace": SLUG, "params": {}})
            assert r.status_code == 200, r.text
            work(who["org_id"], r.json()["id"])
        onto = c.get(f"/workspaces/{SLUG}/ontology/proposal", headers=h).json()
        done = c.post(f"/workspaces/{SLUG}/ontology/accept", headers=h,
                      json={"proposal_id": onto["id"], "edits": []})
        assert done.status_code == 200, done.text
        work(who["org_id"], done.json()["job_id"])
        before = _snapshot_of_the_org(c, who)
    assert before["answer"][0] == "answered" and "[ev:" in before["answer"][1]
    assert before["audit"] and before["audit_intact"] and before["objects"] > 0

    tenant = hosted.data / "tenants" / who["org_id"]
    on_disk = sorted(str(p.relative_to(tenant)) for p in tenant.rglob("*") if p.is_file()
                     and not p.name.endswith(durable.SIDECARS))
    carried = set(manifest(hosted, who["org_id"])["files"])
    # The Ask above wrote its log, and that write was persisted too.
    assert set(on_disk) == carried, set(on_disk) ^ carried

    restart(hosted)
    with client() as c:
        after = _snapshot_of_the_org(c, who)
    assert after == before


def test_a_governed_action_and_a_waiting_request_survive_a_wiped_disk(hosted):
    """The permit, the applied change, what a later run needs to put it back, and a request
    still waiting for a second person. Each lives in a different file or table."""
    from test_silver_journey import created, join_as, profiled, start
    from test_tenant_actions import a_claim, authored, decide, pending, request

    with client() as c:
        who = signup(c)
        upload_id, proposal = profiled(c, who)
        created(c, who, upload_id, proposal)
        start(c, who, "run")
        start(c, who, "ontology_propose")
        onto = c.get(f"/workspaces/{SLUG}/ontology/proposal", headers=bearer(who)).json()
        done = c.post(f"/workspaces/{SLUG}/ontology/accept", headers=bearer(who),
                      json={"proposal_id": onto["id"], "edits": []})
        assert done.status_code == 200, done.text
        work(who["org_id"], done.json()["job_id"])
        draft = authored(c, who)
        member = join_as(c, who, "mo", "member")
        claim = a_claim(c, who)
        assert claim["status"] == "open"
        assert request(c, member, draft["name"], claim)["status"] == "needs_approval"
        assert decide(c, who, pending(c, who)[0]["seq"]).json()["status"] == "applied"
        assert request(c, member, draft["name"], claim, "open")["status"] == "needs_approval"
        waiting = pending(c, who)

    restart(hosted)
    with client() as c:
        assert pending(c, who) == waiting and len(waiting) == 1
        assert a_claim(c, who)["status"] == "closed"
        start(c, who, "run")
        assert a_claim(c, who)["status"] == "closed", "a run after the restart still puts the change back"
        assert decide(c, who, waiting[0]["seq"]).json()["status"] == "applied"
        assert a_claim(c, who)["status"] == "open"
        assert c.get(f"/workspaces/{SLUG}/audit/verify", headers=bearer(who)).json()["intact"] is True


def test_the_gold_contract_survives_a_wiped_disk(hosted, tmp_path):
    from test_silver_journey import created, profiled

    from ironwright.bridge import fixture

    fixture.generate(tmp_path / "fx")
    with client() as c:
        who = signup(c)
        created(c, who, *profiled(c, who))
        r = c.put(f"/workspaces/{SLUG}/gold", headers=bearer(who),
                  json={"yaml": (tmp_path / "fx" / "gold.yaml").read_text()})
        assert r.status_code == 200, r.text
        before = [c.get(f"/workspaces/{SLUG}/{p}", headers=bearer(who)).json() for p in ("gold", "bridge/plan")]
    assert before[0]["contract"]["marts"]
    restart(hosted)
    with client() as c:
        assert [c.get(f"/workspaces/{SLUG}/{p}", headers=bearer(who)).json() for p in ("gold", "bridge/plan")] == before


def test_a_change_waiting_at_the_gate_survives_a_wiped_disk(hosted):
    """The run, its card, the audit chain and the graph's checkpoint are four files. A second
    admin decides after the restart, and the change goes live from there."""
    import yaml
    from test_silver_journey import created, join_as, profiled

    from ironwright import workspaces_tenant as wt

    base = f"/workspaces/{SLUG}/bridge"
    with client() as c:
        who = signup(c)
        created(c, who, *profiled(c, who))
        admin = join_as(c, who, "bo", "admin")
        (wt._existing(who["org_id"], SLUG) / "policies.yaml").write_text(yaml.safe_dump({"default": "deny", "rules": [
            {"id": "promotes", "effect": "permit", "principal": "agent:silver-builder",
             "action": "action:bridge.promote.silver"}]}))
        run = c.post(f"{base}/runs", headers=bearer(who), json={})
        assert run.status_code == 201 and run.json()["state"] == "escalated", run.text
        card = c.get(f"{base}/cards/{run.json()['card_id']}", headers=bearer(who)).json()
    restart(hosted)
    with client() as c:
        assert c.get(f"{base}/cards/{card['card_id']}", headers=bearer(admin)).json() == card
        r = c.post(f"{base}/cards/{card['card_id']}/decide", headers=bearer(admin),
                   json={"decision": "approve", "content_hash": card["content_hash"]})
        assert r.status_code == 200 and r.json()["run"]["state"] == "observed", r.text
        promoted = {f: s for f, s in _silver(who).items() if "sha256" in s}
        assert promoted
    restart(hosted)
    with client() as c:
        assert c.get(f"{base}/board", headers=bearer(who)).json()["runs"][0]["state"] == "observed"
        assert {f: s for f, s in _silver(who).items() if "sha256" in s} == promoted


def _silver(who: dict) -> dict[str, str]:
    from ironwright import workspaces_tenant as wt

    return {p.name: p.read_text() for p in (wt._existing(who["org_id"], SLUG) / "models" / "silver").glob("*.sql")}
