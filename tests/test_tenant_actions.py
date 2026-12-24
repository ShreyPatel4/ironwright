"""Governed actions on a customer's own workspace, over real routes and the real worker.

The walk: upload, profile, create, run, propose and accept an ontology, then author an
action, request it as a member, and decide it as an owner. No stubs.
"""
from __future__ import annotations

import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from fastapi.testclient import TestClient
from test_silver_journey import (
    PASSWORD,
    SLUG,
    bearer,
    created,
    join_as,
    profiled,
    start,
    work,
)

from ironwright import workspaces_tenant
from ironwright.config import tenant_dir
from ironwright.ontology import actions_propose
from ironwright.ontology.store import OntologyStore
from ironwright.platform_api import NOT_FOUND, create_platform_app

ACTIONS = f"/workspaces/{SLUG}/actions"
SET_STATUS = {"template": "set_status", "object_type": "Claim", "request_role": "member",
              "values": ["open", "closed"]}


@pytest.fixture()
def client(meta_db):
    with TestClient(create_platform_app()) as c:
        yield c


@pytest.fixture()
def owner(client):
    r = client.post("/auth/signup", json={"email": "ann@example.com", "password": PASSWORD, "org_name": "Org Ann"})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture()
def ws(client, owner):
    """A workspace with an accepted ontology and built objects."""
    upload_id, proposal = profiled(client, owner)
    created(client, owner, upload_id, proposal)
    start(client, owner, "run")
    start(client, owner, "ontology_propose")
    onto = client.get(f"/workspaces/{SLUG}/ontology/proposal", headers=bearer(owner)).json()
    done = client.post(f"/workspaces/{SLUG}/ontology/accept", headers=bearer(owner),
                       json={"proposal_id": onto["id"], "edits": []})
    assert done.status_code == 200, done.text
    work(owner["org_id"], done.json()["job_id"])
    return owner


def authored(c: TestClient, who: dict, **over) -> dict:
    body = {**SET_STATUS, **over}
    draft = c.post(f"{ACTIONS}/propose", headers=bearer(who), json=body)
    assert draft.status_code == 200, draft.text
    done = c.post(f"{ACTIONS}/accept", headers=bearer(who), json={**body, "draft_id": draft.json()["id"]})
    assert done.status_code == 200, done.text
    return draft.json()


def a_claim(c: TestClient, who: dict) -> dict:
    r = c.get(f"/workspaces/{SLUG}/objects/Claim", headers=bearer(who))
    assert r.status_code == 200, r.text
    return r.json()[0]


def request(c: TestClient, who: dict, action: str, claim: dict, status: str = "closed", **extra) -> dict:
    r = c.post(f"{ACTIONS}/{action}", headers=bearer(who),
               json={"params": {"claim_id": claim["_id"], "status": status}, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def pending(c: TestClient, who: dict) -> list[dict]:
    r = c.get(f"/workspaces/{SLUG}/approvals", headers=bearer(who))
    assert r.status_code == 200, r.text
    return r.json()


def decide(c: TestClient, who: dict, seq: int, decision: str = "approve"):
    return c.post(f"/workspaces/{SLUG}/approvals/{seq}/decide", headers=bearer(who),
                  json={"decision": decision})


def history(c: TestClient, who: dict, claim: dict) -> list:
    r = c.get(f"/workspaces/{SLUG}/objects/Claim/{claim['_id']}/dashboard", headers=bearer(who))
    assert r.status_code == 200, r.text
    return r.json()["_history"]


# ---------------------------------------------------------------- authoring

def test_the_templates_come_from_data_and_nothing_is_callable_before_accept(client, ws):
    got = client.get(ACTIONS, headers=bearer(ws))
    assert got.status_code == 200, got.text
    assert {t["name"] for t in got.json()["templates"]} == {"set_status", "flag_for_review", "assign_owner", "add_note"}
    assert got.json()["accepted"] == []
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    r = client.post(f"{ACTIONS}/set_status_claim", headers=bearer(member),
                    json={"params": {"claim_id": claim["_id"], "status": "closed"}})
    assert r.status_code == 404 or r.json()["status"] in ("denied", "rejected"), r.text


def test_a_draft_permits_the_picked_role_and_requires_approval_by_default(client, ws):
    draft = client.post(f"{ACTIONS}/propose", headers=bearer(ws), json=SET_STATUS)
    assert draft.status_code == 200, draft.text
    d = draft.json()
    assert d["name"] == "set_status_claim"
    assert d["requires_approval"] is True
    assert d["approver_roles"] == ["owner", "admin"]
    assert d["policy_rule"]["effect"] == "permit"
    assert d["policy_rule"]["action"] == "action:set_status_claim"
    assert "member" in d["policy_rule"]["when"] and "viewer" not in d["policy_rule"]["when"]
    assert d["params"]["claim_id"] == "Claim"
    assert d["plain"] and "—" not in d["plain"]
    # a draft writes nothing
    assert client.get(ACTIONS, headers=bearer(ws)).json()["accepted"] == []


def test_accept_writes_policies_and_an_audit_row(client, ws):
    authored(client, ws)
    got = client.get(ACTIONS, headers=bearer(ws)).json()
    assert [a["name"] for a in got["accepted"]] == ["set_status_claim"]
    audit = client.get(f"/workspaces/{SLUG}/audit", headers=bearer(ws)).json()
    assert audit[0]["action"] == "action.accept" and audit[0]["actor"] == f"user:{ws['user_id']}"
    gov = client.get(f"/workspaces/{SLUG}/ontology", headers=bearer(ws)).json()
    assert "set_status_claim" in gov["describe"]["actions"]


def test_accept_refuses_a_draft_id_that_does_not_match_the_body(client, ws):
    draft = client.post(f"{ACTIONS}/propose", headers=bearer(ws), json=SET_STATUS).json()
    r = client.post(f"{ACTIONS}/accept", headers=bearer(ws),
                    json={**SET_STATUS, "request_role": "admin", "draft_id": draft["id"]})
    assert r.status_code == 409, r.text
    assert client.get(ACTIONS, headers=bearer(ws)).json()["accepted"] == []


@pytest.mark.parametrize("bad", [
    {"template": "delete_everything"},
    {"object_type": "Nope"},
    {"request_role": "viewer"},
    {"values": ["ok'] or True or ['"]},
    {"name": "propose"},
])
def test_a_bad_draft_is_a_422(client, ws, bad):
    r = client.post(f"{ACTIONS}/propose", headers=bearer(ws), json={**SET_STATUS, **bad})
    assert r.status_code == 422, r.text


def test_a_member_cannot_author_and_a_viewer_cannot_request(client, ws):
    member = join_as(client, ws, "mo", "member")
    assert client.post(f"{ACTIONS}/propose", headers=bearer(member), json=SET_STATUS).status_code == 403
    authored(client, ws)
    viewer = join_as(client, ws, "vi", "viewer")
    claim = a_claim(client, ws)
    r = client.post(f"{ACTIONS}/set_status_claim", headers=bearer(viewer),
                    json={"params": {"claim_id": claim["_id"], "status": "closed"}})
    assert r.status_code == 403, r.text


def test_an_admin_only_permit_denies_a_member(client, ws):
    authored(client, ws, request_role="admin")
    member = join_as(client, ws, "mo", "member")
    out = request(client, member, "set_status_claim", a_claim(client, ws))
    assert out["status"] == "denied", out


# ---------------------------------------------------------------- request and decide

def test_a_member_request_waits_and_the_owner_approves_with_before_and_after(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    before = history(client, ws, claim)
    out = request(client, member, "set_status_claim", claim)
    assert out["status"] == "needs_approval", out
    assert history(client, ws, claim) == before, "an object changed before a human decided"

    [row] = pending(client, ws)
    assert row["actor"] == f"user:{member['user_id']}"
    [change] = row["preview"]
    assert change["after"]["status"] == "closed"
    assert change["before"]["status"] != "closed"

    r = decide(client, ws, row["seq"])
    assert r.status_code == 200, r.text
    assert r.json()["result"]["status"] == "applied", r.json()
    got = client.get(f"/workspaces/{SLUG}/objects/Claim/{claim['_id']}", headers=bearer(ws)).json()
    assert got["status"] == "closed"
    assert pending(client, ws) == []
    assert decide(client, ws, row["seq"]).status_code == 404  # decided once
    audit = client.get(f"/workspaces/{SLUG}/audit", headers=bearer(ws)).json()
    assert audit[0]["approved_by"] == f"user:{ws['user_id']}"
    assert client.get(f"/workspaces/{SLUG}/audit/verify", headers=bearer(ws)).json()["intact"] is True


def test_a_requester_cannot_decide_their_own_request(client, ws):
    authored(client, ws, request_role="admin")
    admin = join_as(client, ws, "ad", "admin")
    claim = a_claim(client, ws)
    out = request(client, admin, "set_status_claim", claim)
    assert out["status"] == "needs_approval", out
    [row] = pending(client, ws)
    for decision in ("approve", "deny"):
        r = client.post(f"/workspaces/{SLUG}/approvals/{row['seq']}/decide", headers=bearer(admin),
                        json={"decision": decision, "approved_by": f"user:{ws['user_id']}"})
        assert r.status_code == 403, r.text
    assert len(pending(client, ws)) == 1
    assert decide(client, ws, row["seq"]).json()["result"]["status"] == "applied"


def test_a_member_cannot_decide(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    request(client, member, "set_status_claim", a_claim(client, ws))
    [row] = pending(client, ws)
    other = join_as(client, ws, "mi", "member")
    assert decide(client, other, row["seq"]).status_code == 403


def test_deny_leaves_the_object_alone(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    before = history(client, ws, claim)
    request(client, member, "set_status_claim", claim)
    [row] = pending(client, ws)
    r = decide(client, ws, row["seq"], "deny")
    assert r.status_code == 200 and r.json()["status"] == "denied", r.text
    assert history(client, ws, claim) == before
    assert pending(client, ws) == []
    assert client.get(f"/workspaces/{SLUG}/audit/verify", headers=bearer(ws)).json()["intact"] is True


def test_a_value_outside_the_list_is_rejected(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    out = request(client, member, "set_status_claim", a_claim(client, ws), status="paid")
    assert out["status"] == "rejected", out


def test_the_status_precondition_holds(client, ws):
    authored(client, ws, requires_approval=False, allowed_statuses=["closed"])
    member = join_as(client, ws, "mo", "member")
    out = request(client, member, "set_status_claim", a_claim(client, ws))
    assert out["status"] == "rejected" and "precondition" in out["reason"], out


def test_without_approval_it_applies_once_and_replays(client, ws):
    authored(client, ws, requires_approval=False)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    before = len(history(client, ws, claim))
    first = request(client, member, "set_status_claim", claim, idempotency_key="k-1")
    assert first["status"] == "applied", first
    again = request(client, member, "set_status_claim", claim, idempotency_key="k-1")
    assert again["replayed"] is True and again["action_run"] == first["action_run"]
    assert len(history(client, ws, claim)) == before + 1, "a replay wrote a second version"
    assert client.get(f"/workspaces/{SLUG}/audit/verify", headers=bearer(ws)).json()["intact"] is True


def test_the_object_page_shows_permitted_actions(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    r = client.get(f"/workspaces/{SLUG}/objects/Claim/{claim['_id']}/dashboard", headers=bearer(member))
    assert r.status_code == 200, r.text
    [a] = r.json()["_allowed_actions"]
    assert a["action"] == "set_status_claim" and a["allowed"] is True and a["requires_approval"] is True
    viewer = join_as(client, ws, "vi", "viewer")
    r = client.get(f"/workspaces/{SLUG}/objects/Claim/{claim['_id']}/dashboard", headers=bearer(viewer))
    assert r.json()["_allowed_actions"][0]["allowed"] is False


@pytest.mark.parametrize("template,params", [
    ("flag_for_review", {"reason": "amount looks high"}),
    ("assign_owner", {"owner": "ann@example.com"}),
    ("add_note", {"note": "called the holder"}),
])
def test_every_template_applies(client, ws, template, params):
    draft = authored(client, ws, template=template, values=None, requires_approval=False)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    r = client.post(f"{ACTIONS}/{draft['name']}", headers=bearer(member),
                    json={"params": {"claim_id": claim["_id"], **params}})
    assert r.status_code == 200 and r.json()["status"] == "applied", r.text


# ---------------------------------------------------------------- Ask offers, never fires

def test_ask_offers_a_permitted_action_with_evidence_and_does_not_fire_it(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    before = history(client, ws, claim)
    r = client.post(f"/workspaces/{SLUG}/ask", headers=bearer(member),
                    json={"question": f"Get claim {claim['_id']}: what is its status?"})
    assert r.status_code == 200, r.text
    ans = r.json()
    assert ans["status"] == "answered", ans
    [offer] = ans["offers"]
    assert offer["action"] == "set_status_claim"
    assert offer["params"] == {"claim_id": claim["_id"]}
    assert offer["evidence"] and set(offer["evidence"]) <= set(ans["citations"])
    assert offer["rule"] == "tenant-action-set_status_claim"
    assert history(client, ws, claim) == before
    assert pending(client, ws) == []


def test_ask_offers_nothing_the_caller_is_not_permitted_to_request(client, ws):
    authored(client, ws, request_role="admin")
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    ans = client.post(f"/workspaces/{SLUG}/ask", headers=bearer(member),
                      json={"question": f"Get claim {claim['_id']}: what is its status?"}).json()
    assert ans["status"] == "answered", ans
    assert ans["offers"] == []


def test_ask_offers_nothing_when_the_question_matches_no_action(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    ans = client.post(f"/workspaces/{SLUG}/ask", headers=bearer(member),
                      json={"question": f"Get claim {claim['_id']}: how much is it?"}).json()
    assert ans["status"] == "answered", ans
    assert ans["offers"] == []


def test_governance_lists_the_accepted_action_and_who_approves(client, ws):
    draft = authored(client, ws)
    got = client.get(f"/workspaces/{SLUG}/governance", headers=bearer(ws))
    assert got.status_code == 200, got.text
    assert got.json()["actions"][draft["name"]]["requires_approval"] is True
    assert got.json()["actions"][draft["name"]]["approver_roles"] == ["owner", "admin"]
    assert draft["policy_rule"]["id"] in [r["id"] for r in got.json()["rules"]]


def test_the_governance_dry_run_gives_the_answer_the_action_would_get(client, ws):
    draft = authored(client, ws)
    member, viewer = join_as(client, ws, "mo", "member"), join_as(client, ws, "vi", "viewer")

    def allowed(principal: str, **env) -> bool:
        r = client.post(f"/workspaces/{SLUG}/governance/check", headers=bearer(ws),
                        json={"principal": principal, "action": f"action:{draft['name']}", "env": env})
        assert r.status_code == 200, r.text
        return r.json()["decision"]["allowed"]

    assert allowed(f"user:{member['user_id']}") is True
    assert allowed(f"user:{viewer['user_id']}") is False
    assert allowed("user:nobody") is False
    # The role is the one the org holds, so a body cannot claim another.
    assert allowed(f"user:{viewer['user_id']}", role="owner") is False


def test_an_export_carries_the_accepted_actions(client, ws):
    """policies.yaml goes out with a permit in it, so the action it permits goes too."""
    draft = authored(client, ws)
    r = client.post(f"/orgs/{ws['org_slug']}/exports", headers=bearer(ws))
    assert r.status_code in (200, 202), r.text
    work(ws["org_id"], r.json()["id"])
    got = client.get(f"/orgs/{ws['org_slug']}/exports/{r.json()['id']}/download", headers=bearer(ws))
    assert got.status_code == 200, got.text
    with zipfile.ZipFile(io.BytesIO(got.content)) as z:
        stored = yaml.safe_load(z.read(f"workspaces/{SLUG}/actions.yaml"))
    assert [a["name"] for a in stored["actions"]] == [draft["name"]]


def test_a_caller_cannot_plant_the_key_an_approval_will_use(client, ws):
    """decide() runs under approval-<seq>. A member who could store a result under that key
    first would turn someone's approval into a replay that says applied and changes nothing."""
    draft = authored(client, ws)
    note = authored(client, ws, template="add_note", values=None, requires_approval=False)
    planter, asker = join_as(client, ws, "mo", "member"), join_as(client, ws, "di", "member")
    claim = a_claim(client, ws)
    refused = client.post(f"{ACTIONS}/{note['name']}", headers=bearer(planter), json={
        "params": {"claim_id": claim["_id"], "note": "x"}, "idempotency_key": "approval-7"})
    assert refused.status_code == 422, refused.text
    request(client, asker, draft["name"], claim)
    [row] = pending(client, ws)
    done = decide(client, ws, row["seq"]).json()
    assert done["result"]["action"] == draft["name"] and "replayed" not in done["result"]
    assert a_claim(client, ws)["status"] == "closed"


def test_two_callers_with_one_key_do_not_share_a_result(client, ws):
    draft = authored(client, ws, requires_approval=False)
    mo, di = join_as(client, ws, "mo", "member"), join_as(client, ws, "di", "member")
    claim = a_claim(client, ws)
    assert request(client, mo, draft["name"], claim, "closed", idempotency_key="k")["status"] == "applied"
    other = request(client, di, draft["name"], claim, "open", idempotency_key="k")
    assert other["status"] == "applied" and "replayed" not in other
    assert a_claim(client, ws)["status"] == "open"


def test_setting_a_value_back_again_is_not_a_replay(client, ws):
    draft = authored(client, ws, requires_approval=False)
    claim = a_claim(client, ws)
    for status in ("closed", "open", "closed"):
        got = request(client, ws, draft["name"], claim, status)
        assert got["status"] == "applied" and "replayed" not in got
        assert a_claim(client, ws)["status"] == status


def test_a_refused_request_does_not_clear_someone_elses(client, ws):
    draft = authored(client, ws, request_role="admin")
    admin, member = join_as(client, ws, "al", "admin"), join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    assert request(client, admin, draft["name"], claim)["status"] == "needs_approval"
    assert request(client, member, draft["name"], claim)["status"] == "denied"
    [row] = pending(client, ws)
    assert row["actor"] == f"user:{admin['user_id']}"
    assert decide(client, ws, row["seq"], "deny").json()["status"] == "denied"
    assert pending(client, ws) == []


def test_an_applied_action_survives_the_next_run(client, ws):
    draft = authored(client, ws)
    member, claim = join_as(client, ws, "mo", "member"), a_claim(client, ws)
    request(client, member, draft["name"], claim)
    [row] = pending(client, ws)
    assert decide(client, ws, row["seq"]).json()["status"] == "applied"
    for _ in range(2):
        start(client, ws, "run")
        assert a_claim(client, ws)["status"] == "closed"
        assert [h["changed_by"] for h in history(client, ws, claim)].count(f"user:{member['user_id']}") == 1
    others = client.get(f"/workspaces/{SLUG}/objects/Claim", headers=bearer(ws)).json()[1:]
    assert all("note" not in o for o in others)


def _reaccept(c: TestClient, who: dict, edits: list[dict]) -> None:
    start(c, who, "ontology_propose")
    onto = c.get(f"/workspaces/{SLUG}/ontology/proposal", headers=bearer(who)).json()
    done = c.post(f"/workspaces/{SLUG}/ontology/accept", headers=bearer(who),
                  json={"proposal_id": onto["id"], "edits": edits})
    assert done.status_code == 200, done.text
    work(who["org_id"], done.json()["job_id"])


@pytest.mark.parametrize("new_name", ["Case", "Claimant"])
def test_an_applied_action_follows_an_object_whose_type_was_renamed(client, ws, new_name):
    """An id starts with three letters of the type, so one of these moves every id."""
    draft = authored(client, ws, requires_approval=False)
    note = authored(client, ws, template="add_note", values=None, requires_approval=False)
    claim = a_claim(client, ws)
    request(client, ws, draft["name"], claim)
    r = client.post(f"{ACTIONS}/{note['name']}", headers=bearer(ws),
                    json={"params": {"claim_id": claim["_id"], "note": "called them"}})
    assert r.json()["status"] == "applied", r.text
    _reaccept(client, ws, [{"op": "rename_object", "object": "Claim", "to": new_name}])
    for _ in range(2):  # the second build starts from ids the audit log has never seen
        rows = client.get(f"/workspaces/{SLUG}/objects/{new_name}", headers=bearer(ws)).json()
        [mine] = [o for o in rows if o.get("note")]
        assert (mine["status"], mine["note"], mine["_title"]) == ("closed", "called them", claim["_title"])
        start(client, ws, "run")


def test_an_applied_action_never_lands_on_another_row_when_the_key_changes(client, owner, tmp_path):
    """Two whole number keys that run opposite ways, so key 2 in one is row 11 in the other."""
    f = tmp_path / "tickets.csv"
    f.write_text("ticket_id,queue_no,subject,status\n"
                 + "".join(f"{i},{13 - i},subject {i},open\n" for i in range(1, 13)))
    upload_id, proposal = profiled(client, owner, [f])
    created(client, owner, upload_id, proposal)
    start(client, owner, "run")
    _reaccept(client, owner, [])

    def state() -> dict[str, str]:
        rows = client.get(f"/workspaces/{SLUG}/objects/Ticket", headers=bearer(owner)).json()
        return {o["subject"]: o["status"] for o in rows if o["status"] != "open"}

    draft = authored(client, owner, object_type="Ticket", requires_approval=False)
    rows = client.get(f"/workspaces/{SLUG}/objects/Ticket", headers=bearer(owner)).json()
    [two] = [o for o in rows if o["subject"] == "subject 2"]
    r = client.post(f"{ACTIONS}/{draft['name']}", headers=bearer(owner),
                    json={"params": {"ticket_id": two["_id"], "status": "closed"}})
    assert r.json()["status"] == "applied" and state() == {"subject 2": "closed"}
    spec = yaml.safe_load((tenant_dir(owner["org_id"]) / "workspaces" / SLUG / "ontology.yaml").read_text())
    key = spec["object_types"]["Ticket"]["sources"][0]["key"]
    other = {"ticket_id": "queue_no", "queue_no": "ticket_id"}[key]
    _reaccept(client, owner, [{"op": "set_key", "object": "Ticket", "key": other}])
    assert state() == {}, "no row under the new key is known to be that one, so none is changed"
    log = (tenant_dir(owner["org_id"]) / "workspaces" / SLUG).rglob("ontology.json")
    assert [json.loads(p.read_text())["edits_with_no_place"] for p in log if "reports" in str(p)] == [1]
    _reaccept(client, owner, [{"op": "set_key", "object": "Ticket", "key": key}])
    assert state() == {"subject 2": "closed"}


def test_the_latest_note_wins_across_a_rename(client, ws):
    note = authored(client, ws, template="add_note", values=None, requires_approval=False)
    claim = a_claim(client, ws)
    client.post(f"{ACTIONS}/{note['name']}", headers=bearer(ws),
                json={"params": {"claim_id": claim["_id"], "note": "FIRST"}})
    _reaccept(client, ws, [{"op": "rename_object", "object": "Claim", "to": "Case"}])
    again = authored(client, ws, template="add_note", values=None, requires_approval=False, object_type="Case")

    def noted() -> list[dict]:
        rows = client.get(f"/workspaces/{SLUG}/objects/Case", headers=bearer(ws)).json()
        return [o for o in rows if o.get("note")]

    [mine] = noted()
    client.post(f"{ACTIONS}/{again['name']}", headers=bearer(ws),
                json={"params": {"case_id": mine["_id"], "note": "SECOND"}})
    start(client, ws, "run")
    assert [o["note"] for o in noted()] == ["SECOND"]


def test_an_applied_action_outlives_a_build_that_died_halfway(client, ws):
    draft = authored(client, ws, requires_approval=False)
    claim = a_claim(client, ws)
    assert claim["status"] == "open"
    request(client, ws, draft["name"], claim)
    store = OntologyStore(workspaces_tenant.load_workspace(ws["org_id"], SLUG).paths.ontology_db)
    store.reset()  # what a build does first, and then nothing else
    store.con.close()
    _reaccept(client, ws, [{"op": "rename_object", "object": "Claim", "to": "Case"}])
    rows = client.get(f"/workspaces/{SLUG}/objects/Case", headers=bearer(ws)).json()
    assert [o["status"] for o in rows if o["_title"] == claim["_title"]] == ["closed"]


def test_a_store_from_an_older_build_asks_for_a_run_before_it_takes_an_action(client, ws):
    draft = authored(client, ws, requires_approval=False)
    claim = a_claim(client, ws)
    store = OntologyStore(workspaces_tenant.load_workspace(ws["org_id"], SLUG).paths.ontology_db)
    store.con.execute("delete from built_keys")
    store.con.close()
    got = request(client, ws, draft["name"], claim)
    assert got["status"] == "rejected" and "run the pipeline once" in got["reason"], got
    assert a_claim(client, ws)["status"] == "open"
    start(client, ws, "run")
    assert request(client, ws, draft["name"], claim)["status"] == "applied"
    start(client, ws, "run")
    assert a_claim(client, ws)["status"] == "closed"


def test_a_property_someone_dropped_does_not_come_back_with_an_edit(client, ws):
    draft = authored(client, ws, requires_approval=False)
    note = authored(client, ws, template="add_note", values=None, requires_approval=False)
    claim = a_claim(client, ws)
    request(client, ws, draft["name"], claim)
    for text in ("one", "two"):
        client.post(f"{ACTIONS}/{note['name']}", headers=bearer(ws),
                    json={"params": {"claim_id": claim["_id"], "note": text}})
    _reaccept(client, ws, [{"op": "drop_property", "object": "Claim", "property": "status"}])
    rows = client.get(f"/workspaces/{SLUG}/objects/Claim", headers=bearer(ws)).json()
    assert all("status" not in o for o in rows)
    assert [o["note"] for o in rows if o.get("note")] == ["two"]


@pytest.mark.parametrize("type_name", ["Return", "Class", "Role", "Params", "Principal"])
def test_a_type_with_an_awkward_name_can_still_be_acted_on(client, ws, type_name):
    """returns.csv is a fair file to bring. Python and the policy env use some of these words."""
    d = tenant_dir(ws["org_id"]) / "workspaces" / SLUG
    onto = yaml.safe_load((d / "ontology.yaml").read_text())
    onto["object_types"][type_name] = onto["object_types"].pop("Claim")
    for link in (onto.get("link_types") or {}).values():
        link.update({k: type_name for k in ("from", "to") if link[k] == "Claim"})
    (d / "ontology.yaml").write_text(yaml.safe_dump(onto, sort_keys=False))
    start(client, ws, "run")
    draft = authored(client, ws, object_type=type_name, requires_approval=False, request_role="owner",
                     allowed_statuses=["open"])
    def first():
        return client.get(f"/workspaces/{SLUG}/objects/{type_name}", headers=bearer(ws)).json()[0]
    def ask(status):
        r = client.post(f"{ACTIONS}/{draft['name']}", headers=bearer(ws),
                        json={"params": {next(iter(draft["params"])): first()["_id"], "status": status}})
        assert r.status_code == 200, r.text
        return r.json()
    assert first()["status"] == "open"
    got = ask("closed")
    assert got["status"] == "applied", got
    assert first()["status"] == "closed"
    assert ask("open")["status"] == "rejected"


def test_approving_an_action_that_is_gone_says_so_and_deny_clears_it(client, ws):
    draft = authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    request(client, member, draft["name"], a_claim(client, ws))
    [row] = pending(client, ws)
    (tenant_dir(ws["org_id"]) / "workspaces" / SLUG / "actions.yaml").write_text("actions: []\n")
    got = decide(client, ws, row["seq"])
    assert got.status_code == 409 and "no longer an action" in got.json()["detail"], got.text
    assert decide(client, ws, row["seq"], "deny").status_code == 200
    assert pending(client, ws) == []


def test_accepts_at_the_same_time_all_land(client, ws):
    bodies = [{**SET_STATUS, "template": t, "values": None} for t in ("flag_for_review", "assign_owner", "add_note")]
    drafts = [client.post(f"{ACTIONS}/propose", headers=bearer(ws), json=b).json() for b in bodies]

    def go(pair):
        body, draft = pair
        return actions_propose.accept(ws["org_id"], SLUG, body, draft["id"], f"user:{ws['user_id']}")["action"]
    bodies = [{k: v for k, v in b.items() if v is not None} for b in bodies]
    with ThreadPoolExecutor(3) as pool:
        names = set(pool.map(go, zip(bodies, drafts, strict=True)))
    got = client.get(ACTIONS, headers=bearer(ws)).json()["accepted"]
    assert {a["name"] for a in got} == names and len(names) == 3
    rules = client.get(f"/workspaces/{SLUG}/governance", headers=bearer(ws)).json()["rules"]
    assert {f"tenant-action-{n}" for n in names} <= {r["id"] for r in rules}


def test_two_decisions_at_once_settle_a_request_once(client, ws):
    draft = authored(client, ws)
    member, admin = join_as(client, ws, "mo", "member"), join_as(client, ws, "al", "admin")
    request(client, member, draft["name"], a_claim(client, ws))
    [row] = pending(client, ws)
    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(lambda a: decide(client, *a), [(ws, row["seq"], "approve"), (admin, row["seq"], "deny")]))
    assert sorted(r.status_code for r in got) == [200, 404], [r.text for r in got]


def test_a_param_the_action_does_not_declare_is_rejected(client, ws):
    draft = authored(client, ws)
    claim = a_claim(client, ws)
    r = client.post(f"{ACTIONS}/{draft['name']}", headers=bearer(ws), json={
        "params": {"claim_id": claim["_id"], "status": "closed", "approved_by_cfo": "yes"}})
    assert r.json()["status"] == "rejected" and "approved_by_cfo" in r.json()["reason"], r.text
    assert pending(client, ws) == []


def test_a_member_cannot_say_they_ask_for_someone_else(client, ws):
    draft = authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    request(client, member, draft["name"], a_claim(client, ws), on_behalf_of=f"user:{ws['user_id']}")
    rows = client.get(f"/workspaces/{SLUG}/audit", headers=bearer(ws)).json()
    assert next(r for r in rows if r["action"] == draft["name"])["on_behalf_of"] is None


# ---------------------------------------------------------------- another org

def test_org_b_cannot_see_propose_request_or_decide_on_org_a(client, ws):
    authored(client, ws)
    member = join_as(client, ws, "mo", "member")
    claim = a_claim(client, ws)
    request(client, member, "set_status_claim", claim)
    [row] = pending(client, ws)
    b = client.post("/auth/signup", json={"email": "bob@example.com", "password": PASSWORD,
                                          "org_name": "Org Bob"}).json()
    calls = [
        ("GET", ACTIONS, None),
        ("POST", f"{ACTIONS}/propose", SET_STATUS),
        ("POST", f"{ACTIONS}/accept", {**SET_STATUS, "draft_id": "x"}),
        ("POST", f"{ACTIONS}/set_status_claim", {"params": {"claim_id": claim["_id"], "status": "closed"}}),
        ("GET", f"/workspaces/{SLUG}/approvals", None),
        ("POST", f"/workspaces/{SLUG}/approvals/{row['seq']}/decide", {"decision": "approve"}),
        ("POST", f"/workspaces/{SLUG}/approvals/{row['seq']}/decide", {"decision": "deny"}),
    ]
    for method, url, body in calls:
        r = client.request(method, url, headers=bearer(b), json=body)
        assert r.status_code == 404 and r.json()["detail"] == NOT_FOUND, (method, url, r.text)
    assert len(pending(client, ws)) == 1


# ---------------------------------------------------------------- API tokens

def _token(c, who, name="ci"):
    r = c.post(f"/orgs/{who['org_slug']}/tokens", headers=bearer(who), json={"name": name, "scopes": ["act:request"]})
    assert r.status_code == 201, r.text
    return r.json()


def _permit_tokens(who, action):
    """What an operator writes by hand: accepting an action permits people only."""
    path = tenant_dir(who["org_id"]) / "workspaces" / SLUG / "policies.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["rules"].append({"id": "tokens-may-ask", "effect": "permit", "principal": "service:*",
                         "action": f"action:{action}", "when": "role in ['member']"})
    path.write_text(yaml.safe_dump(doc))


def test_accepting_an_action_does_not_permit_tokens(client, ws):
    action = authored(client, ws)["name"]
    assert request(client, _token(client, ws), action, a_claim(client, ws))["status"] == "denied"
    assert pending(client, ws) == []


def test_a_token_asks_and_someone_other_than_its_maker_approves(client, ws):
    action = authored(client, ws)["name"]
    _permit_tokens(ws, action)
    made, claim = _token(client, ws), a_claim(client, ws)
    assert request(client, made, action, claim)["status"] == "needs_approval"
    (row,) = pending(client, ws)
    assert row["actor"] == f"service:{made['id']}"
    mine = decide(client, ws, row["seq"])
    assert mine.status_code == 403 and "your own API token" in mine.json()["detail"]
    other = decide(client, join_as(client, ws, "ada", "admin"), row["seq"])
    assert other.status_code == 200 and other.json()["status"] == "applied", other.text


def test_a_revoked_tokens_request_cannot_be_approved(client, ws):
    action = authored(client, ws)["name"]
    _permit_tokens(ws, action)
    made = _token(client, ws)
    request(client, made, action, a_claim(client, ws))
    (row,) = pending(client, ws)
    ada = join_as(client, ws, "ada", "admin")
    assert client.delete(f"/orgs/{ws['org_slug']}/tokens/{made['id']}", headers=bearer(ws)).status_code == 200
    assert decide(client, ada, row["seq"]).json()["status"] == "denied"


def test_a_token_never_runs_an_action_that_needs_no_approval(client, ws):
    action = authored(client, ws, requires_approval=False)["name"]
    _permit_tokens(ws, action)
    claim = a_claim(client, ws)
    r = client.post(f"{ACTIONS}/{action}", headers=bearer(_token(client, ws)),
                    json={"params": {"claim_id": claim["_id"], "status": "closed"}})
    assert r.status_code == 403 and "without an approval" in r.json()["detail"]
    assert len(history(client, ws, claim)) == 1
    last = client.get(f"/workspaces/{SLUG}/audit?limit=1", headers=bearer(ws)).json()[0]
    assert (last["action"], last["status"]) == (action, "denied") and last["actor"].startswith("service:")
