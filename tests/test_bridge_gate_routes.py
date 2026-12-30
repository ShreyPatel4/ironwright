"""The promotion gate over HTTP, with the door closed and real sessions.

A real customer journey up to a workspace with a silver draft (upload, profile job,
create), then the bridge routes only. The approver is a second admin, because the owner
who starts the run is the requester and can never approve it.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from ironwright import workspaces_tenant as wt
from ironwright.bridge import gate
from ironwright.config import tenant_dir
from ironwright.jobs.store import JobStore
from ironwright.jobs.worker import Worker
from ironwright.platform_api import create_platform_app

UPLOADS = Path(__file__).parent / "fixtures" / "tenant_ws" / "uploads" / "fixture"
PASSWORD = "correct-horse-9"
SLUG = "acme-claims"
PERMIT = {"default": "deny", "rules": [
    {"id": "silver-builder-promotes", "effect": "permit", "principal": "agent:silver-builder",
     "action": "action:bridge.promote.silver"}]}


def bearer(who: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {who['token']}"}


@pytest.fixture()
def client(meta_db):
    with TestClient(create_platform_app()) as c:
        yield c


def signup(c: TestClient, email: str, org: str) -> dict:
    r = c.post("/auth/signup", json={"email": email, "password": PASSWORD, "org_name": org})
    assert r.status_code == 201, r.text
    return r.json()


def join_as(c: TestClient, owner: dict, label: str, role: str) -> dict:
    made = c.post(f"/orgs/{owner['org_slug']}/invites", headers=bearer(owner),
                  json={"email": f"{label}@example.com", "role": role})
    assert made.status_code == 201, made.text
    got = c.post("/auth/accept-invite", json={"token": made.json()["token"], "password": PASSWORD})
    assert got.status_code in (200, 201), got.text
    return got.json()


def workspace(c: TestClient, who: dict, permit: bool = True) -> Path:
    files = [("files", (f.name, f.read_bytes(), "text/csv")) for f in sorted(UPLOADS.glob("*.csv"))]
    made = c.post("/uploads", headers=bearer(who), files=files)
    assert made.status_code == 201, made.text
    job = c.post(f"/uploads/{made.json()['id']}/profile", headers=bearer(who))
    assert job.status_code == 202, job.text
    Worker(JobStore()).run_once(job.json()["id"])
    proposal = c.get(f"/uploads/{made.json()['id']}/proposal", headers=bearer(who)).json()
    r = c.post("/workspaces", headers=bearer(who), json={
        "from_upload": made.json()["id"], "slug": SLUG, "spec": proposal["workspace"],
        "silver": {"declined": [], "renames": {}}})
    assert r.status_code == 201, r.text
    d = wt._existing(who["org_id"], SLUG)
    if permit:  # the customer's own policy file; no screen owns it yet
        (d / "policies.yaml").write_text(yaml.safe_dump(PERMIT))
    return d


def digest(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(folder)).encode() + p.read_bytes())
    return h.hexdigest()


def base(name: str = SLUG) -> str:
    return f"/workspaces/{name}/bridge"


def start_run(c: TestClient, who: dict) -> dict:
    r = c.post(f"{base()}/runs", headers=bearer(who), json={})
    assert r.status_code == 201, r.text
    return r.json()


def decide(c: TestClient, who: dict, card: dict, decision: str = "approve", reason: str = ""):
    return c.post(f"{base()}/cards/{card['card_id']}/decide", headers=bearer(who),
                  json={"decision": decision, "content_hash": card["content_hash"], "reason": reason})


def test_a_silver_run_promotes_only_after_a_second_admin_approves(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    member = join_as(client, owner, "cy", "member")
    d = workspace(client, owner)
    models_before = digest(d / "models")

    out = start_run(client, owner)
    assert out["state"] == "escalated" and out["interrupted"]
    assert digest(d / "models") == models_before   # nothing live before interrupt()

    card = client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(owner)).json()
    assert card["kind"] == "promotion"
    assert "policies.holder" in card["compliance"]["masked"]
    assert "Jos" not in str(card["samples"])        # the holder never reaches the inbox

    board = client.get(f"{base()}/board", headers=bearer(member)).json()
    assert board["queue"][0]["card_id"] == out["card_id"]
    cell = next(x for x in board["cells"] if x["layer"] == "silver" and x["agent"] == "agent:silver-builder")
    assert cell["retries"] == 1 and cell["escalations"] == 1

    assert decide(client, member, card).status_code == 403
    refused = decide(client, owner, card)
    assert refused.status_code == 422 and "requester" in refused.json()["detail"]
    assert digest(d / "models") == models_before

    done = decide(client, admin, card)
    assert done.status_code == 200, done.text
    assert done.json()["run"]["state"] == "observed"
    policies = next((d / "models" / "silver").glob("*policies.sql")).read_text()
    assert "sha256" in policies
    assert client.get(f"{base()}/board", headers=bearer(owner)).json()["queue"] == []


def _card(c, who, out):
    return c.get(f"{base()}/cards/{out['card_id']}", headers=bearer(who)).json()


def _queue(c, who):
    return c.get(f"{base()}/board", headers=bearer(who)).json()["queue"]


def test_without_a_permit_the_approval_is_not_spent(client):
    """It used to be recorded and then denied, and the run could never be approved again."""
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner, permit=False)
    before = digest(d / "models")
    card = _card(client, owner, start_run(client, owner))
    r = decide(client, admin, card)
    assert r.status_code == 422 and "bridge.promote.silver" in r.json()["detail"]
    assert digest(d / "models") == before
    assert [q["card_id"] for q in _queue(client, owner)] == [card["card_id"]]
    (d / "policies.yaml").write_text(yaml.safe_dump(PERMIT))
    assert decide(client, admin, card).json()["run"]["state"] == "observed"


def _permit(c, who, allow, layer="silver"):
    return c.post(f"{base()}/permits", headers=bearer(who), json={"layer": layer, "allow": allow})


def _said(c, who):
    [p] = c.get(f"{base()}/board", headers=bearer(who)).json()["permits"]
    return p


def test_an_admin_gives_the_permit_on_the_board_and_a_promotion_goes_through(client):
    """Until now a customer could only do this in a file no screen or route could write."""
    owner = signup(client, "ann@example.com", "Org Ann")
    admin, member = join_as(client, owner, "bo", "admin"), join_as(client, owner, "cy", "member")
    d = workspace(client, owner, permit=False)
    card = _card(client, owner, start_run(client, owner))
    assert card["permit"]["allowed"] is False and _said(client, member)["allowed"] is False
    assert decide(client, admin, card).status_code == 422

    assert _permit(client, member, True).status_code == 403
    assert _permit(client, owner, True, "gold").status_code == 422
    assert not (d / "policies.yaml").exists()
    given = _permit(client, owner, True)
    assert given.status_code == 200 and given.json()["allowed"] and given.json()["given"], given.text
    # One exact rule and nothing wider.
    assert yaml.safe_load((d / "policies.yaml").read_text()) == {"default": "deny", "rules": [
        {"id": "bridge-promote-silver", "effect": "permit", "principal": "agent:silver-builder",
         "action": "action:bridge.promote.silver"}]}
    assert _permit(client, owner, True).status_code == 200      # again changes nothing
    assert len(yaml.safe_load((d / "policies.yaml").read_text())["rules"]) == 1

    # The permit is not an approval: the requester still cannot approve.
    assert decide(client, owner, card).status_code == 422
    assert _card(client, owner, {"card_id": card["card_id"]})["permit"]["allowed"] is True
    assert decide(client, admin, card).json()["run"]["state"] == "observed"

    log = client.get(f"{base()}/audit", headers=bearer(member)).json()
    assert log["intact"] is True
    permits = [r for r in log["rows"] if r["kind"] == "permit"]
    assert [(r["actor"], r["status"], r["layer"]) for r in permits] == [(f"user:{owner['user_id']}", "given", "silver")]
    assert any(r["kind"] == "promote" and r["approved_by"] == f"user:{admin['user_id']}" for r in log["rows"])
    assert not any(r["kind"] == "step" for r in log["rows"])


def test_a_permit_taken_back_stops_the_next_promotion(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner, permit=False)
    (d / "policies.yaml").write_text(yaml.safe_dump({"default": "deny", "rules": [
        {"id": "mine", "effect": "forbid", "principal": "service:*", "action": "*"}]}))
    assert _permit(client, owner, True).status_code == 200
    card = _card(client, owner, start_run(client, owner))
    back = _permit(client, admin, False)
    assert back.status_code == 200 and back.json()["allowed"] is False
    assert [r["id"] for r in yaml.safe_load((d / "policies.yaml").read_text())["rules"]] == ["mine"]
    assert decide(client, admin, card).status_code == 422
    assert [q["card_id"] for q in _queue(client, owner)] == [card["card_id"]]
    assert _permit(client, admin, False).status_code == 200     # nothing left to take back


def test_a_rule_somebody_wrote_by_hand_is_never_changed(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner)
    was = (d / "policies.yaml").read_text()
    said = _said(client, owner)
    assert said["allowed"] is True and said["given"] is False and "silver-builder-promotes" in said["reason"]
    refused = _permit(client, owner, False)
    assert refused.status_code == 422 and "silver-builder-promotes" in refused.json()["detail"]
    (d / "policies.yaml").write_text(yaml.safe_dump({"default": "deny", "rules": [
        {"id": "no-agents", "effect": "forbid", "principal": "agent:*", "action": "action:bridge.*"}]}))
    refused = _permit(client, owner, True)
    assert refused.status_code == 422 and "no-agents" in refused.json()["detail"]
    assert _said(client, owner)["forbidden"] is True
    assert "bridge-promote-silver" not in (d / "policies.yaml").read_text() and was


def test_no_audit_row_means_no_permit(client, monkeypatch):
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner, permit=False)
    with monkeypatch.context() as m:
        m.setattr(gate.BridgeStore, "_append", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
        with pytest.raises(OSError):
            _permit(client, owner, True)
    assert not (d / "policies.yaml").exists() and _said(client, owner)["allowed"] is False


def test_whoever_changed_the_choices_cannot_approve_what_was_drafted_from_them(client):
    """An admin could change the Map step, reject the card, and approve the redraft of their
    own choices. The requester never saw them, so one person had decided alone."""
    owner = signup(client, "ann@example.com", "Org Ann")
    bo, cy = join_as(client, owner, "bo", "admin"), join_as(client, owner, "cy", "admin")
    d = workspace(client, owner)
    first = _card(client, owner, start_run(client, owner))
    assert first["chosen_by"] == []
    assert _rewrite(client, bo, policies={"holder": "policy_holder"}).status_code == 200
    live = digest(d / "models")
    again = decide(client, bo, first, "reject", reason="use my names").json()["run"]
    card = _card(client, owner, again)
    assert card["chosen_by"] == [f"user:{bo['user_id']}"]
    refused = decide(client, bo, card)
    assert refused.status_code == 422 and "you changed the choices" in refused.json()["detail"]
    assert digest(d / "models") == live
    assert decide(client, cy, card).json()["run"]["state"] == "observed"


def test_two_admins_are_never_stuck_after_one_changed_the_choices(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    start_run(client, owner)
    _rewrite(client, bo, policies={"holder": "policy_holder"})
    # Bo asks, so Bo answers for the choices, and the other admin approves.
    card = _card(client, bo, start_run(client, bo))
    assert card["chosen_by"] == []
    assert decide(client, bo, card).status_code == 422
    assert decide(client, owner, card).json()["run"]["state"] == "observed"


def test_saving_the_same_choices_again_makes_nobody_an_author(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    first = _card(client, owner, start_run(client, owner))
    assert _rewrite(client, bo).status_code == 200
    again = decide(client, bo, first, "reject", reason="once more").json()["run"]
    card = _card(client, owner, again)
    assert card["chosen_by"] == [] and decide(client, bo, card).json()["run"]["state"] == "observed"


def _by_spec(c, who, d):
    cols = next(s for s in yaml.safe_load((d / "workspace.yaml").read_text())["sources"] if s["name"] == "claims")["columns"]
    r = c.post(f"/workspaces/{SLUG}/sources/claims/spec", headers=bearer(who),
               json={"columns": [x for x in cols if x["name"] != "status"]})
    assert r.status_code == 200, r.text


def _by_redraft(c, who, d, job_as=None):
    head = (UPLOADS / "claims.csv").read_text(encoding="utf-8-sig").splitlines()[0]
    body = "\n".join([head, *(f"C-{i},P-100,{i},2026-01-0{i % 9 + 1},open," for i in range(1, 40))]) + "\n"
    up = c.post("/uploads", headers=bearer(who), files=[("files", ("claims.csv", body.encode(), "text/csv"))]).json()
    r = c.post(f"/workspaces/{SLUG}/sources/claims/versions", headers=bearer(who), json={"upload": f"{up['id']}/claims.csv"})
    assert r.status_code == 201, r.text
    job = c.post("/jobs", headers=bearer(job_as or who), json={"workspace": SLUG, "kind": "silver_draft"})
    Worker(JobStore()).run_once(job.json()["id"])


@pytest.mark.parametrize("how", [_by_spec, _by_redraft])
def test_changing_a_source_makes_you_an_author_too(client, how):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo, cy = join_as(client, owner, "bo", "admin"), join_as(client, owner, "cy", "admin")
    d = workspace(client, owner)
    first = _card(client, owner, start_run(client, owner))
    how(client, bo, d)
    card = _card(client, owner, decide(client, bo, first, "reject", reason="again").json()["run"])
    assert card["chosen_by"] == [f"user:{bo['user_id']}"] and card["content_hash"] != first["content_hash"]
    assert decide(client, bo, card).status_code == 422
    if card["kind"] == "promotion":
        assert decide(client, cy, card).json()["run"]["state"] == "observed"


def _new_version(c, who, source="claims"):
    body = (UPLOADS / "claims.csv").read_bytes()
    up = c.post("/uploads", headers=bearer(who), files=[("files", ("claims.csv", body, "text/csv"))]).json()
    return c.post(f"/workspaces/{SLUG}/sources/{source}/versions", headers=bearer(who), json={"upload": f"{up['id']}/claims.csv"})


def test_your_own_token_does_not_hide_you(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo, cy = join_as(client, owner, "bo", "admin"), join_as(client, owner, "cy", "admin")
    d = workspace(client, owner)
    made = client.post(f"/orgs/{owner['org_slug']}/tokens", headers=bearer(bo), json={"name": "t", "scopes": ["run"]})
    assert made.status_code in (200, 201), made.text
    first = _card(client, owner, start_run(client, owner))
    _by_redraft(client, cy, d, job_as=made.json())     # Cy brings the file, Bo's token redrafts from it
    card = _card(client, owner, decide(client, bo, first, "reject", reason="again").json()["run"])
    assert f"user:{bo['user_id']}" in card["chosen_by"]
    assert decide(client, bo, card).status_code == 422


def test_a_run_asked_for_during_a_source_change_waits_for_it(client, monkeypatch):
    """It must not start from the old source and record the change as already seen."""
    import threading

    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    real, out, waited = wt.add_source_version, [], []
    run = threading.Thread(target=lambda: out.append(start_run(client, owner)))

    def slow(*a, **k):
        run.start()
        run.join(0.7)
        waited.append(run.is_alive())
        return real(*a, **k)
    with monkeypatch.context() as m:
        m.setattr(wt, "add_source_version", slow)
        assert _new_version(client, bo).status_code == 201
    run.join(60)
    assert waited == [True]
    # Ann's run saw Bo's source, so Bo is no late author. Ann's own later change names only Ann.
    _rewrite(client, owner, policies={"holder": "policy_holder"})
    card = _card(client, owner, decide(client, bo, _card(client, owner, out[0]), "reject", reason="x").json()["run"])
    assert card["chosen_by"] == [f"user:{owner['user_id']}"]


def test_a_known_author_does_not_cover_for_an_unknown_one(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    first = _card(client, owner, start_run(client, owner))
    spec = yaml.safe_load((d / "workspace.yaml").read_text())
    spec["sources"][0]["columns"].pop()
    (d / "workspace.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
    _rewrite(client, owner, policies={"holder": "policy_holder"})
    card = _card(client, owner, decide(client, bo, first, "reject", reason="x").json()["run"])
    assert set(card["chosen_by"]) == {"unknown", f"user:{owner['user_id']}"}
    assert decide(client, bo, card).status_code == 422


def test_a_refused_change_makes_nobody_an_author(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    assert _new_version(client, bo, "ghost").status_code == 404
    assert json.loads((d / "silver_draft.json").read_text())["chose"] == {}
    (d / "silver_draft.json").write_text("{oops")
    assert _new_version(client, bo).status_code == 422


def test_a_log_that_cannot_be_read_stops_a_decision_before_it_starts(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    log = d / "bridge" / "audit.jsonl"
    log.write_bytes(b"{oops\n" + log.read_bytes())
    assert decide(client, admin, card).status_code == 422
    assert _card(client, owner, card)["decision"] is None


def test_a_forbid_with_a_condition_leaves_the_permit_on_offer(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner, permit=False)
    (d / "policies.yaml").write_text(yaml.safe_dump({"rules": [
        {"id": "payroll", "effect": "forbid", "principal": "*", "action": "action:bridge.*", "when": "'payroll' in tables"}]}))
    assert _said(client, owner)["per_change"] == [] and _permit(client, owner, True).status_code == 200
    assert _said(client, owner)["per_change"] == ["payroll"]
    assert decide(client, admin, _card(client, owner, start_run(client, owner))).json()["run"]["state"] == "observed"


def test_a_change_with_no_name_on_it_can_be_approved_by_nobody(client):
    """A file edited by hand, or a run from before the fingerprint."""
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    first = _card(client, owner, start_run(client, owner))
    run = next((d / "bridge" / "runs").glob("run-*.json"))
    old = json.loads(run.read_text())
    del old["source"]["inputs"], old["source"]["choices"]
    run.write_text(json.dumps(old))
    card = _card(client, owner, decide(client, bo, first, "reject", reason="again").json()["run"])
    assert card["chosen_by"] == ["unknown"]
    refused = decide(client, bo, card)
    assert refused.status_code == 422 and "Start a new run" in refused.json()["detail"]
    assert decide(client, bo, _card(client, owner, start_run(client, owner))).json()["run"]["state"] == "observed"


def test_a_choice_made_while_a_redraft_runs_is_kept(client, monkeypatch):
    from ironwright.ingest import silver_draft as sd

    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    real, done = sd.draft, []

    def slow(*a, **k):
        out = real(*a, **k)
        if not done:
            done.append(_rewrite(client, bo, policies={"holder": "policy_holder"}).status_code)
        return out
    with monkeypatch.context() as m:
        m.setattr(sd, "draft", slow)
        sd.redraft(owner["org_id"], SLUG, lambda *_: None, by=f"user:{owner['user_id']}")
    saved = sd.read_saved(owner["org_id"], SLUG)
    assert done == [200] and saved["renames"] == {"policies": {"holder": "policy_holder"}}
    assert f"user:{bo['user_id']}" in saved["chose"]


def test_the_board_opens_on_broken_workspace_files(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    for text in ("rules: [{effect: permit, action: 3}]", "rules: [{effect: permit, action: [a]}]", "rules: ["):
        (d / "policies.yaml").write_text(text)
        assert _said(client, owner)["allowed"] is False, text
        assert _card(client, owner, card)["permit"] is None
        assert _permit(client, owner, True).status_code == 422
    (d / "workspace.yaml").unlink()
    assert _said(client, owner)["allowed"] is False
    assert _permit(client, owner, True).status_code == 422


def test_a_damaged_audit_log_says_so(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner)
    start_run(client, owner)
    path = d / "bridge" / "audit.jsonl"
    good = path.read_bytes()
    lines = good.split(b"\n")

    def read():
        return client.get(f"{base()}/audit", headers=bearer(owner)).json()
    assert read()["intact"] is True
    for bad in (b"{oops", b"[1]", b"\xff\xfe"):
        path.write_bytes(b"\n".join([lines[0], bad, *lines[2:]]))
        assert read()["intact"] is False and read()["total"] == 1, bad
    path.write_bytes(good.replace(b"drafted", b"DRAFTED", 1))
    assert read()["intact"] is False
    path.unlink()
    assert read()["intact"] is False


@pytest.mark.parametrize("effect,general", [("permit", False), ("forbid", True)])
def test_a_rule_with_a_condition_is_answered_on_the_card(client, effect, general):
    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner, permit=False)
    rules = [{"id": "narrow", "effect": effect, "principal": "agent:silver-builder",
              "action": "action:bridge.promote.silver", "when": "'claims' in tables"}]
    (d / "policies.yaml").write_text(yaml.safe_dump({"rules": rules + (PERMIT["rules"] if general else [])}))
    was = (d / "policies.yaml").read_text()
    assert _said(client, owner)["per_change"] == ["narrow"]
    assert _card(client, owner, start_run(client, owner))["permit"]["allowed"] is (effect == "permit")
    if not general:
        assert _permit(client, owner, True).status_code == 422
    assert (d / "policies.yaml").read_text() == was


def test_a_permit_that_cannot_be_saved_is_not_given(client, monkeypatch):
    from ironwright.bridge import permits

    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner, permit=False)
    with monkeypatch.context() as m:
        m.setattr(permits, "_write", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
        assert _permit(client, owner, True).status_code == 422
    rows = client.get(f"{base()}/audit", headers=bearer(owner)).json()["rows"]
    assert [r["status"] for r in rows] == ["failed", "given"] and not (d / "policies.yaml").exists()
    with monkeypatch.context() as m:
        m.setattr(wt, "MAX_YAML_BYTES", 40)
        with pytest.raises(permits.GateError, match="too large"):
            m.setattr(wt, "load_workspace", lambda *a: type("P", (), {"policies": {}}))
            permits.change(owner["org_id"], SLUG, "silver", True, "user:x")


def test_taking_the_permit_back_waits_for_a_decision_in_progress(client, monkeypatch):
    import threading

    from ironwright.bridge import gate, permits

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    workspace(client, owner, permit=False)
    _permit(client, owner, True)
    card = _card(client, owner, start_run(client, owner))
    real, waited = gate.decide, []
    back = threading.Thread(target=permits.change, args=(owner["org_id"], SLUG, "silver", False, "user:x"))

    def slow(*a, **k):
        back.start()
        back.join(0.5)
        waited.append(back.is_alive())
        return real(*a, **k)
    monkeypatch.setattr(gate, "decide", slow)
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    back.join(10)
    assert waited == [True] and _said(client, owner)["allowed"] is False


def test_a_card_from_before_this_field_still_matches_its_hash():
    from ironwright.bridge.gate import Change

    old = Change(layer="silver", models={"01_a.sql": "select 1 as a"}, agent="agent:x", requested_by="user:y")
    body = {k: v for k, v in old.to_dict().items() if k not in ("note", "chosen_by", "reads")}
    was = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    assert Change.from_dict(body).content_hash() == was
    old.chosen_by = ["user:z"]
    assert old.content_hash() != was                            # and a name in it is signed


def test_a_promotion_that_fails_changes_nothing_and_can_be_tried_again(client, monkeypatch):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    third = join_as(client, owner, "di", "admin")
    member = join_as(client, owner, "cy", "member")
    d = workspace(client, owner)
    before = digest(d / "models")
    card = _card(client, owner, start_run(client, owner))
    real, puts = Path.replace, []

    def full(self, target):
        if Path(target).parent.name == "silver":
            puts.append(target)
            if len(puts) == 2:
                raise OSError(28, "No space left on device")
        return real(self, target)

    with monkeypatch.context() as m:
        m.setattr(Path, "replace", full)
        r = decide(client, admin, card)
    assert len(puts) >= 2
    assert r.status_code == 200 and r.json()["run"]["state"] == "approved", r.text
    assert "try again" in r.json()["run"]["refused"]
    assert digest(d / "models") == before, "half a change went live"
    assert _queue(client, owner)[0]["unfinished"] is True and _card(client, owner, card)["unfinished"] is True

    assert decide(client, member, card).status_code == 403
    assert decide(client, owner, card).status_code == 422  # the requester cannot finish it either
    done = decide(client, third, card).json()
    assert done["run"]["state"] == "observed" and done["decision"]["by"] == f"user:{admin['user_id']}"
    assert digest(d / "models") != before and _queue(client, owner) == []
    assert decide(client, third, card).status_code == 422


def test_a_disk_that_stays_full_leaves_the_old_models_whole(client, monkeypatch):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    silver = d / "models" / "silver"
    (silver / "01_claims.sql").write_text((silver / "01_claims.sql").read_text() + "-- older\n")
    before = digest(d / "models")
    card = _card(client, owner, start_run(client, owner))
    real, renames = Path.replace, []

    def second_fails(self, target):
        if self.parent.name == "new":
            renames.append(self.name)
            if len(renames) == 2:
                raise OSError(28, "No space left on device")
        return real(self, target)

    write = Path.write_text

    def no_space(self, *a, **k):
        if self.suffix == ".sql" and renames:
            raise OSError(28, "No space left on device")
        return write(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(Path, "replace", second_fails)
        m.setattr(Path, "write_text", no_space)
        assert decide(client, admin, card).json()["run"]["state"] == "approved"
    assert len(renames) == 2 and digest(d / "models") == before
    assert decide(client, admin, card).json()["run"]["state"] == "observed"


def test_a_crash_after_the_change_went_live_can_be_finished(client, monkeypatch):
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    real = gate.transition

    def dies(store, run_id, to, *a, **k):
        if to == gate.State.PROMOTED:
            raise OSError("killed")
        return real(store, run_id, to, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(gate, "transition", dies)
        assert decide(client, admin, card).json()["run"]["state"] == "approved"
    live = digest(d / "models")
    r = decide(client, admin, card, "reject", "changed my mind")
    assert r.status_code == 422 and "live already" in r.json()["detail"]
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    assert digest(d / "models") == live and _queue(client, owner) == []
    assert _rewrite(client, owner).json()["gated"] is True
    rows = [x for x in gate.BridgeStore(d / "bridge").audit_rows() if x["kind"] == "promote"]
    assert len(rows) == 1


def test_a_retry_writes_again_when_the_live_models_are_not_the_approved_ones(client, monkeypatch):
    """The promotion wrote, kept its key and died. The board must not say observed over a raw model."""
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    policies = next((d / "models" / "silver").glob("*policies.sql"))
    raw = policies.read_text()
    card = _card(client, owner, start_run(client, owner))
    real = gate.transition

    def dies(store, run_id, to, *a, **k):
        if to == gate.State.PROMOTED:
            raise OSError("killed")
        return real(store, run_id, to, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(gate, "transition", dies)
        decide(client, admin, card)
    assert "sha256" in policies.read_text()
    assert _rewrite(client, owner).json()["gated"] is True and "sha256" in policies.read_text()
    policies.write_text(raw)  # by any other road
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    assert "sha256" in policies.read_text()


def test_a_half_swapped_change_cannot_be_rejected_only_finished(client, monkeypatch):
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    silver = d / "models" / "silver"
    (silver / "01_claims.sql").write_text((silver / "01_claims.sql").read_text() + "-- older\n")
    card = _card(client, owner, start_run(client, owner))

    def killed(folder, files):
        (folder / "01_claims.sql").write_text(files["01_claims.sql"])
        raise OSError("killed")

    with monkeypatch.context() as m:
        m.setattr(gate, "swap_models", killed)
        decide(client, admin, card)
    r = decide(client, admin, card, "reject", "no")
    assert r.status_code == 422 and "part of it" in r.json()["detail"]
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    assert "sha256" in next(silver.glob("*policies.sql")).read_text()


def test_an_unfinished_card_never_refuses_both_answers(client, monkeypatch):
    """One table came to match the change by another road, and one moved on. A retry is refused
    then, so a reject has to work."""
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    silver = workspace(client, owner) / "models" / "silver"
    (silver / "01_claims.sql").write_text((silver / "01_claims.sql").read_text() + "-- older\n")
    card = _card(client, owner, start_run(client, owner))
    with monkeypatch.context() as m:
        m.setattr(gate, "swap_models", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
        decide(client, admin, card)
    assert _rewrite(client, owner, policies={"premium": "yearly_premium"}).json()["gated"] is False
    assert decide(client, admin, card).status_code == 422
    r = decide(client, admin, card, "reject", "draft it again")
    assert r.status_code == 200 and r.json()["run"]["state"] == "escalated", r.text


def test_the_swap_works_on_a_volume_without_hard_links(tmp_path, monkeypatch):
    import os

    from ironwright.bridge import gate

    folder = tmp_path / "models" / "silver"
    folder.mkdir(parents=True)
    (folder / "02_a.sql").write_text("old")
    monkeypatch.setattr(os, "link", lambda *a: (_ for _ in ()).throw(OSError("not supported")))
    gate.swap_models(folder, {"01_a.sql": "new", "03_b.sql": "b"})
    assert {p.name: p.read_text() for p in folder.iterdir()} == {"01_a.sql": "new", "03_b.sql": "b"}


def test_an_approval_that_never_went_live_can_be_taken_back(client, monkeypatch):
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    with monkeypatch.context() as m:
        m.setattr(gate, "swap_models", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
        assert decide(client, admin, card).json()["run"]["state"] == "approved"
    assert _rewrite(client, owner, policies={"premium": "yearly_premium"}).json()["gated"] is False
    assert "Reject it" in decide(client, admin, card).json()["detail"]
    assert decide(client, admin, card, "reject").status_code == 422  # still needs a reason
    again = decide(client, admin, card, "reject", "draft it on today's models").json()
    assert again["run"]["state"] == "escalated"
    assert [q["card_id"] for q in _queue(client, owner)] == [again["run"]["card_id"]]
    assert decide(client, admin, card).status_code == 422  # the first card is over
    assert decide(client, admin, _card(client, owner, again["run"])).json()["run"]["state"] == "observed"
    assert "yearly_premium" in next((d / "models" / "silver").glob("*policies.sql")).read_text()
    assert gate.BridgeStore(d / "bridge").verify_audit_chain()


def test_a_crash_between_the_card_and_the_run_can_be_tried_again(client, monkeypatch):
    from ironwright.bridge import gate

    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    with monkeypatch.context() as m:
        m.setattr(gate, "transition", lambda *a, **k: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError):
            decide(client, admin, card)
    assert _queue(client, owner)[0]["unfinished"] is True
    assert decide(client, admin, card).json()["run"]["state"] == "observed"


def _rewrite(c, who, **renames):
    return c.post(f"/workspaces/{SLUG}/silver/draft", headers=bearer(who),
                  json={"declined": [], "renames": renames})


def test_a_renumbered_model_replaces_the_old_one(client):
    """A redraft can give policies another number. Two files for one table both run, and the
    last one wins, which put the raw names back."""
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    silver = workspace(client, owner) / "models" / "silver"
    old = next(silver.glob("*_policies.sql"))
    old.rename(silver / "09_policies.sql")
    card = _card(client, owner, start_run(client, owner))
    assert card["diff"][old.name].startswith("--- live/09_policies.sql")
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    assert [p.name for p in silver.glob("*_policies.sql")] == [old.name]


def test_the_map_step_cannot_undo_what_a_person_approved(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    assert _rewrite(client, owner).json()["gated"] is False
    assert decide(client, admin, _card(client, owner, start_run(client, owner))).json()["run"]["state"] == "observed"
    live = digest(d / "models")
    r = _rewrite(client, owner, policies={"holder": "policy_holder"})
    assert r.status_code == 200 and r.json()["gated"] is True, r.text
    assert digest(d / "models") == live
    # The choice is kept, and it goes live the way everything else does now.
    card = _card(client, owner, start_run(client, owner))
    assert "policies.policy_holder" in card["compliance"]["masked"]
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    assert "policy_holder" in next((d / "models" / "silver").glob("*policies.sql")).read_text()


def test_a_renamed_column_that_left_the_spec_does_not_block_a_run(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner)
    assert _rewrite(client, owner, policies={"premium": "yearly_premium"}).status_code == 200
    policies = next(s for s in wt._spec_of(d)["sources"] if s["name"] == "policies")
    wt.update_source_spec(owner["org_id"], SLUG, "policies", columns=[c for c in policies["columns"] if c["name"] != "premium"])
    card = _card(client, owner, start_run(client, owner))
    added = [ln for text in card["diff"].values() for ln in text.splitlines() if ln.startswith("+")]
    assert added and not any("yearly_premium" in ln for ln in added)


def test_a_card_made_before_the_live_models_changed_is_refused(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    other = _card(client, owner, start_run(client, owner))
    assert _rewrite(client, owner, policies={"premium": "yearly_premium"}).status_code == 200
    live = digest(d / "models")
    for stale in (card, other):
        r = decide(client, admin, stale)
        assert r.status_code == 422 and "live models changed" in r.json()["detail"]
    assert digest(d / "models") == live
    again = decide(client, admin, card, "reject", "draft it on today's models").json()
    assert decide(client, admin, _card(client, owner, again["run"])).json()["run"]["state"] == "observed"
    assert "yearly_premium" in next((d / "models" / "silver").glob("*policies.sql")).read_text()


@pytest.mark.parametrize("gone", ["removed", "demoted"])
def test_nobody_can_approve_for_a_requester_who_lost_the_role(client, gone):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    before = digest(d / "models")
    card = _card(client, owner, start_run(client, admin))
    path = f"/orgs/{owner['org_slug']}/members/{admin['user_id']}"
    r = client.delete(path, headers=bearer(owner)) if gone == "removed" else \
        client.put(path, headers=bearer(owner), json={"role": "member"})
    assert r.status_code == 200, r.text
    r = decide(client, owner, card)
    assert r.status_code == 422 and "no longer ask" in r.json()["detail"]
    assert digest(d / "models") == before


def test_a_rename_in_the_map_step_does_not_hide_personal_data(client):
    """The cast and the trim change the values, so only the name could tell. It was renamed."""
    owner = signup(client, "ann@example.com", "Org Ann")
    rows = "".join(f"C{i},Person {i},19{50 + i}-07-{10 + i}, Mixed{i}@Example.com \n" for i in range(12))
    up = client.post("/uploads", headers=bearer(owner), files=[
        ("files", ("customers.csv", ("customer_no,name,dob,email\n" + rows).encode(), "text/csv"))])
    job = client.post(f"/uploads/{up.json()['id']}/profile", headers=bearer(owner))
    Worker(JobStore()).run_once(job.json()["id"])
    spec = client.get(f"/uploads/{up.json()['id']}/proposal", headers=bearer(owner)).json()["workspace"]
    r = client.post("/workspaces", headers=bearer(owner), json={
        "from_upload": up.json()["id"], "slug": SLUG, "spec": spec,
        "silver": {"declined": [], "renames": {"customers": {"dob": "born", "email": "handle"}}}})
    assert r.status_code == 201, r.text
    out = start_run(client, owner)
    card = client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(owner))
    assert set(card.json()["compliance"]["masked"]) == {"customers.born", "customers.handle", "customers.name"}
    for raw in ("1955-07", "@Example.com", "@example.com", "Person 5"):
        assert raw not in card.text


def test_a_persons_name_is_hashed_and_a_products_name_is_not(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    people = "customer_no,name\n" + "".join(f"C{i},Person {i}\n" for i in range(12))
    goods = "sku,name,city\n" + "".join(f"S{i},Kettle {i},Town {i}\n" for i in range(12))
    up = client.post("/uploads", headers=bearer(owner), files=[
        ("files", ("customers.csv", people.encode(), "text/csv")), ("files", ("products.csv", goods.encode(), "text/csv"))])
    job = client.post(f"/uploads/{up.json()['id']}/profile", headers=bearer(owner))
    Worker(JobStore()).run_once(job.json()["id"])
    spec = client.get(f"/uploads/{up.json()['id']}/proposal", headers=bearer(owner)).json()["workspace"]
    r = client.post("/workspaces", headers=bearer(owner), json={
        "from_upload": up.json()["id"], "slug": SLUG, "spec": spec,
        "silver": {"declined": [], "renames": {"customers": {"name": "city"}}}})
    assert r.status_code == 201, r.text
    card = client.get(f"{base()}/cards/{start_run(client, owner)['card_id']}", headers=bearer(owner))
    assert card.json()["compliance"]["masked"] == ["customers.city"]
    assert "Person 3" not in card.text and "Kettle 3" in card.text and "Town 3" in card.text


def test_a_broken_workspace_file_is_a_422_and_records_nothing(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    (d / "workspace.yaml").write_text("kind: nonsense\n")
    assert client.post(f"{base()}/runs", headers=bearer(owner), json={}).status_code == 422
    assert decide(client, admin, card).status_code == 422
    assert _card(client, owner, card)["decision"] is None


def test_a_line_cut_off_by_a_crash_does_not_close_the_board(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    card = _card(client, owner, start_run(client, owner))
    for name in ("cards.jsonl", "audit.jsonl"):
        with open(d / "bridge" / name, "a") as f:
            f.write('{"card_id": "card-0')
    assert _queue(client, owner)[0]["card_id"] == card["card_id"]
    assert decide(client, admin, card).json()["run"]["state"] == "observed"
    from ironwright.bridge import gate
    assert gate.BridgeStore(d / "bridge").verify_audit_chain()


def test_a_run_cannot_ask_to_be_judged_on_a_few_rows(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    workspace(client, owner)
    assert client.post(f"{base()}/runs", headers=bearer(owner), json={"sample_rows": 1}).status_code == 422


def test_a_rejection_goes_back_to_the_agent_and_comes_back_as_a_new_card(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    out = start_run(client, owner)
    card = client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(owner)).json()
    assert decide(client, admin, card, "reject").status_code == 422     # a reason is required
    again = decide(client, admin, card, "reject", reason="not this week").json()
    assert again["run"]["state"] == "escalated"
    assert again["run"]["card_id"] != out["card_id"]
    fresh = client.get(f"{base()}/cards/{again['run']['card_id']}", headers=bearer(owner)).json()
    assert "policies.holder" in fresh["compliance"]["masked"]           # the mask survived the restart


def test_another_org_cannot_see_or_decide_anything(client):
    a = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, a)
    out = start_run(client, a)
    card = client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(a)).json()
    assert (d / "bridge").resolve().is_relative_to(tenant_dir(a["org_id"]).resolve())

    b = signup(client, "bo@example.com", "Org Bo")
    for path in (f"{base()}/board", f"{base()}/cards", f"{base()}/audit", f"{base()}/cards/{out['card_id']}"):
        r = client.get(path, headers=bearer(b))
        assert r.status_code == 404, path
        assert out["card_id"] not in r.text
    assert decide(client, b, card).status_code == 404
    assert client.post(f"{base()}/runs", headers=bearer(b), json={}).status_code == 404
    assert _permit(client, b, True).status_code == 404

    # B's own workspace under the same name answers for B alone.
    workspace(client, b)
    mine = client.get(f"{base()}/board", headers=bearer(b)).json()
    assert mine["runs"] == [] and mine["queue"] == []
    assert client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(b)).status_code == 404
    assert decide(client, b, card).status_code == 404
    assert client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(a)).json()["decision"] is None


def test_a_demo_pack_shows_an_empty_board_and_refuses_a_run(client):
    a = signup(client, "ann@example.com", "Org Ann")
    assert client.get("/workspaces/retail/bridge/board", headers=bearer(a)).json()["runs"] == []
    assert client.post("/workspaces/retail/bridge/runs", headers=bearer(a), json={}).status_code == 403


def test_a_decision_is_not_recorded_when_nothing_could_resume_the_run(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    admin = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    out = start_run(client, owner)
    card = client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(owner)).json()
    (d / "silver_draft.json").unlink()
    r = decide(client, admin, card)
    assert r.status_code == 422 and "silver draft" in r.json()["detail"]
    assert client.get(f"{base()}/cards/{out['card_id']}", headers=bearer(owner)).json()["decision"] is None


# ---------------------------------------------------------------- "Add a source" is not a way around the card

PEOPLE = b"person_id,holder_name\nH-1,Ana Reyes\nH-2,Bo Lind\nH-3,Cy Marsh\n"
RAW_SILVER = {"silver": {"people.sql": "select person_id, holder_name from bronze_people"}}


def _add_people(c, who, models=RAW_SILVER):
    up = c.post("/uploads", headers=bearer(who), files=[("files", ("people.csv", PEOPLE, "text/csv"))]).json()
    src = {"name": "people", "upload": f"{up['id']}/people.csv", "format": "csv",
           "layout": {"delimiter": ",", "header": True, "encoding": "utf-8"},
           "columns": [{"name": "person_id", "type": "string", "key": True}, {"name": "holder_name", "type": "string"}]}
    return c.post(f"/workspaces/{SLUG}/sources", headers=bearer(who),
                  json={"from_upload": up["id"], "sources": [src], "models": models})


def _promote_once(c, owner, admin):
    assert decide(c, admin, _card(c, owner, start_run(c, owner))).json()["run"]["state"] == "observed"


def test_a_new_source_brings_no_silver_past_the_gate(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    _promote_once(client, owner, bo)
    live = digest(d / "models")

    r = _add_people(client, bo)
    assert r.status_code == 201, r.text
    assert digest(d / "models") == live
    assert r.json()["gated"] is True and r.json()["not_written"] == ["silver.people"]
    assert "people" in [s["name"] for s in yaml.safe_load((d / "workspace.yaml").read_text())["sources"]]

    # The way in is the card: the route queued the draft, a run carries it, a second admin approves.
    Worker(JobStore()).run_once(r.json()["draft_job"])
    assert digest(d / "models") == live
    card = _card(client, bo, start_run(client, bo))
    assert "people" in card["tables"] and "Ana Reyes" not in str(card["samples"])
    assert decide(client, bo, card).status_code == 422
    assert digest(d / "models") == live
    assert decide(client, owner, card).json()["run"]["state"] == "observed"
    assert list((d / "models" / "silver").glob("*people.sql"))


def _own_workspace(c, who, files):
    """Files whose join column does not read like a key by its name."""
    up = c.post("/uploads", headers=bearer(who), files=[("files", (n, b, "text/csv")) for n, b in files.items()]).json()
    Worker(JobStore()).run_once(c.post(f"/uploads/{up['id']}/profile", headers=bearer(who)).json()["id"])
    spec = c.get(f"/uploads/{up['id']}/proposal", headers=bearer(who)).json()["workspace"]
    r = c.post("/workspaces", headers=bearer(who), json={"from_upload": up["id"], "slug": SLUG, "spec": spec,
                                                       "silver": {"declined": [], "renames": {}}})
    assert r.status_code == 201, r.text
    d = wt._existing(who["org_id"], SLUG)
    (d / "policies.yaml").write_text(yaml.safe_dump(PERMIT))
    return d


SITES = {"sites.csv": ("site,manager_code\n" + "".join(f"S{i:02d},M{i}\n" for i in range(20))).encode(),
         "visits.csv": ("member_no,site,amt\n" + "".join(f"M-{i},S{i % 20:02d},{i}\n" for i in range(100))
                        + "M-200,s01,5\nM-201,s02,6\n").encode()}


@pytest.mark.parametrize("params", [None, {}])
def test_a_new_source_changes_no_table_that_was_approved(client, params):
    """The queued draft, and also a full redraft: `site` is a key only because two files share it."""
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = _own_workspace(client, owner, SITES)
    _promote_once(client, owner, bo)
    live = {p.name: p.read_text() for p in (d / "models" / "silver").glob("*.sql")}
    assert all('upper(trim("site"))' in sql for sql in live.values())
    job = _add_people(client, bo).json()["draft_job"]
    Worker(JobStore()).run_once(job)
    if params is not None:
        job = client.post("/jobs", headers=bearer(bo), json={"workspace": SLUG, "kind": "silver_draft", "params": params})
        Worker(JobStore()).run_once(job.json()["id"])
    assert decide(client, owner, _card(client, bo, start_run(client, bo))).json()["run"]["state"] == "observed"
    now = {p.name: p.read_text() for p in (d / "models" / "silver").glob("*.sql")}
    assert {n: now[n] for n in live} == live and len(now) == len(live) + 1


def test_a_new_source_that_joins_an_approved_table_still_meets_it(client):
    """Alone, `site` in visits is no key. With sites it is one, so the card has to show both ends."""
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    codes = [f"s{i:02d}" for i in range(20)]
    d = _own_workspace(client, owner, {"visits.csv": ("member_no,site,amt\n" + "".join(
        f"M-{i},{codes[i % 20]},{i}\n" for i in range(100))).encode()})
    _promote_once(client, owner, bo)
    up = client.post("/uploads", headers=bearer(bo), files=[("files", (
        "sites.csv", ("site,manager_code\n" + "".join(f"{c},M{i}\n" for i, c in enumerate(codes))).encode(), "text/csv"))]).json()
    src = {"name": "sites", "upload": f"{up['id']}/sites.csv", "format": "csv",
           "layout": {"delimiter": ",", "header": True, "encoding": "utf-8"},
           "columns": [{"name": "site", "type": "string", "key": True}, {"name": "manager_code", "type": "string"}]}
    r = client.post(f"/workspaces/{SLUG}/sources", headers=bearer(bo), json={"from_upload": up["id"], "sources": [src]})
    Worker(JobStore()).run_once(r.json()["draft_job"])
    card = _card(client, bo, start_run(client, bo))
    assert set(card["tables"]) == {"sites", "visits"}
    assert decide(client, owner, card).json()["run"]["state"] == "observed"
    wt.run_workspace(owner["org_id"], SLUG)
    from ironwright.lake import Lakehouse
    con = Lakehouse(wt.load_workspace(owner["org_id"], SLUG)).connect()
    assert con.execute("select count(*) from silver_visits join silver_sites using (site)").fetchone()[0] == 100
    assert len(list((d / "models" / "silver").glob("*.sql"))) == 2


def test_a_source_is_drafted_beside_another_upload_with_the_same_file_name(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    _promote_once(client, owner, bo)
    up = client.post("/uploads", headers=bearer(bo), files=[("files", ("claims.csv", PEOPLE, "text/csv"))]).json()
    src = {"name": "people", "upload": f"{up['id']}/claims.csv", "format": "csv",
           "layout": {"delimiter": ",", "header": True, "encoding": "utf-8"},
           "columns": [{"name": "person_id", "type": "string", "key": True}, {"name": "holder_name", "type": "string"}]}
    r = client.post(f"/workspaces/{SLUG}/sources", headers=bearer(bo), json={"from_upload": up["id"], "sources": [src]})
    Worker(JobStore()).run_once(r.json()["draft_job"])
    got = JobStore().get(owner["org_id"], r.json()["draft_job"])["result"]
    assert got["errors"] == [] and got["drafted"] == got["sources"]


def test_a_draft_that_cannot_be_queued_still_says_the_source_is_there(client, monkeypatch):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    workspace(client, owner)
    _promote_once(client, owner, bo)

    def full(*_a, **_k):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(JobStore, "enqueue", full)
        r = _add_people(client, bo)
    assert r.status_code == 201 and r.json()["gated"] is True and r.json()["draft_job"] is None


def test_adding_sql_waits_for_a_promotion_that_is_under_way(client):
    import threading

    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner)
    start_run(client, owner)
    out = []
    add = threading.Thread(target=lambda: out.append(_add_people(client, owner)))
    with gate.BridgeStore(d / "bridge").locked():
        add.start()
        add.join(1.5)
        assert add.is_alive() and not (d / "models" / "silver" / "people.sql").exists()
    add.join(60)
    assert out[0].status_code == 201


def test_new_gold_sql_cannot_read_raw_names_past_the_gate_either(client):
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = workspace(client, owner)
    _promote_once(client, owner, bo)
    live = digest(d / "models")
    r = _add_people(client, bo, {"gold": {"names.sql": "select holder_name from bronze_people"}})
    assert r.status_code == 201 and digest(d / "models") == live
    assert r.json()["not_written"] == ["gold.names"]


def test_before_any_approval_a_new_source_brings_its_silver(client):
    """A run that only waits has promoted nothing, so the workspace works as it did."""
    owner = signup(client, "ann@example.com", "Org Ann")
    d = workspace(client, owner)
    start_run(client, owner)
    r = _add_people(client, owner)
    assert r.status_code == 201 and r.json()["gated"] is False and "draft_job" not in r.json()
    assert (d / "models" / "silver" / "people.sql").read_text() == RAW_SILVER["silver"]["people.sql"]
