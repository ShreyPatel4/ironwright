"""What an agent may do without a person. The list is short, and each entry gives its reason."""
import argparse
import json
from fnmatch import fnmatch

import pytest

from ironwright.cli import STAGES
from ironwright.packs import list_packs, load_pack
from ironwright.tracing import Tracer


def alone(pack):
    """The actions some agent is permitted, one of this pack's or any other, and that wait for nobody."""
    permits = [r for r in pack.policies["rules"] if r["effect"] == "permit"]
    agents = {uc["agent"] for uc in pack.usecases["usecases"].values()} | {
        r["principal"] for r in permits if r["principal"].startswith("agent:")}
    return {name for name, a in pack.ontology["actions"].items() if not a.get("requires_approval")
            and any(fnmatch(ag, r["principal"]) and fnmatch(f"action:{name}", r["action"])
                    for ag in agents for r in permits)}


@pytest.mark.parametrize("name", list_packs())
def test_an_action_without_a_person_says_why(name):
    pack = load_pack(name)
    said = {n for n, a in pack.ontology["actions"].items() if str(a.get("unattended") or "").strip()}
    assert said == alone(pack)


def test_no_claim_is_paid_without_a_claims_manager(tmp_path, monkeypatch):
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    pack = load_pack("insurance_claims")
    tracer = Tracer(pack.paths.ensure().traces)
    for stage in ("generate", "migrate", "reconcile", "ontology", "agents", "evals"):
        STAGES[stage](pack, tracer, argparse.Namespace(seed=31, limit=None))
    runs = json.loads((pack.paths.reports / "agents.json").read_text())["claim_triage"]["runs"]
    paid = [r for r in runs if r["outcome"]["action"] == "fast_track_payment"]
    assert len(paid) == 17
    for r in paid:
        assert r["proposal"]["status"] == "needs_approval" and r["interrupted"]
        assert r["review"]["by"] == r["outcome"]["approved_by"] == "user:claims.manager.intake"
    # the other approval in this pack still goes to its own desk
    assert {r["review"]["by"] for r in runs if r["outcome"]["action"] == "refer_to_siu"} == {"user:siu.manager.west"}
    evals = json.loads((pack.paths.reports / "evals.json").read_text())
    tests = next(x for x in evals["layers"] if x["layer"] == "actions")["tests"]
    assert any(t["test"] == "fast_track_payment: without approval it never applies" and t["passed"] for t in tests)
