"""An approval is for a model and for the way its file is read.

The approved SQL masks a column by its name. Whoever moves the names in a source's layout
decides what that SQL reads, so one admin could put raw names into a column nobody masks,
with no SQL and no card. A run now loads a source only the way it was read when a person
approved its model.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from test_bridge_gate_routes import (  # noqa: F401
    PERMIT,
    SLUG,
    _card,
    _own_workspace,
    _promote_once,
    base,
    bearer,
    client,
    decide,
    join_as,
    signup,
    start_run,
)

from ironwright import workspaces_tenant as wt
from ironwright.bridge import gate
from ironwright.jobs.store import JobStore
from ironwright.jobs.worker import Worker
from ironwright.lake import Lakehouse
from ironwright.legacy import reading

COLUMNS = [{"name": "member_no", "type": "string", "key": True}, {"name": "full_name", "type": "string"},
           {"name": "town", "type": "string"}]
FIELDS = [{"name": "member_no", "start": 0, "width": 5}, {"name": "full_name", "start": 5, "width": 20},
          {"name": "town", "start": 25, "width": 10}]
PEOPLE = [(f"M{i:04d}", f"Person{i:03d} Smith", f"Lisbon{i % 7}") for i in range(60)]
FILES = {"fixed_width": ("members.txt", "".join(f"{a:<5}{b:<20}{c:<10}\n" for a, b, c in PEOPLE)),
         "csv": ("members.csv", "".join(f"{a},{b},{c}\n" for a, b, c in PEOPLE))}


def shape(kind: str, order: tuple[int, int, int] = (0, 1, 2)) -> dict:
    """The spec body with the names on the places this order gives them."""
    if kind == "csv":  # no header line, so the declared order names the columns
        return {"columns": [COLUMNS[i] for i in order], "layout": {"delimiter": ",", "header": False, "encoding": "utf-8"}}
    fields = [{**place, "name": FIELDS[i]["name"]} for place, i in zip(FIELDS, order, strict=True)]
    return {"columns": COLUMNS, "layout": {"encoding": "utf-8", "fields": fields}}


SWAPPED = (0, 2, 1)


def job(c, who, kind, params=None) -> dict:
    made = c.post("/jobs", headers=bearer(who), json={"workspace": SLUG, "kind": kind, "params": params or {}})
    assert made.status_code in (200, 201, 202), made.text
    Worker(JobStore()).run_once(made.json()["id"])
    return JobStore().get(who["org_id"], made.json()["id"])


def approved(c, kind) -> tuple[dict, dict, Path]:
    """Two admins, and a workspace whose silver the second one approved and a run loaded."""
    owner = signup(c, "ann@example.com", "Org Ann")
    bo = join_as(c, owner, "bo", "admin")
    name, text = FILES[kind]
    up = c.post("/uploads", headers=bearer(owner), files=[("files", (name, text.encode(), "text/csv"))]).json()
    spec = {"kind": "workspace", "version": 1, "title": "Members", "quality": [], "reconcile": [],
            "sources": [{"name": "members", "upload": f"{up['id']}/{name}", "format": kind, **shape(kind)}]}
    r = c.post("/workspaces", headers=bearer(owner), json={"from_upload": up["id"], "slug": SLUG, "spec": spec})
    assert r.status_code == 201, r.text
    d = wt._existing(owner["org_id"], SLUG)
    (d / "policies.yaml").write_text(yaml.safe_dump(PERMIT))
    assert job(c, owner, "silver_draft")["result"]["drafted"] == 1
    _promote_once(c, owner, bo)
    assert job(c, owner, "run")["state"] == "succeeded"
    assert towns(owner) == {f"Lisbon{i}" for i in range(7)}
    return owner, bo, d


def towns(who) -> set[str]:
    con = Lakehouse(wt.load_workspace(who["org_id"], SLUG)).connect()
    return {t for (t,) in con.execute("select distinct town from silver_members").fetchall()}


def respec(c, who, body) -> None:
    r = c.post(f"/workspaces/{SLUG}/sources/members/spec", headers=bearer(who), json=body)
    assert r.status_code == 200, r.text


def held(c, who) -> str | None:
    return c.get(f"/workspaces/{SLUG}/drift", headers=bearer(who)).json()["sources"]["members"].get("held")


@pytest.mark.parametrize("kind", list(FILES))
@pytest.mark.parametrize("mode", ["append", "full"])
def test_one_admin_cannot_move_names_into_an_open_column(client, kind, mode):  # noqa: F811
    owner, bo, _ = approved(client, kind)
    assert held(client, owner) is None
    respec(client, bo, shape(kind, SWAPPED))
    done = job(client, bo, "run", {"mode": mode})
    assert not any(t.startswith("Person") for t in towns(owner))
    assert done["state"] == "failed" and "second admin" in json.dumps(done["error"])
    assert "second admin" in held(client, owner)


@pytest.mark.parametrize("kind", list(FILES))
def test_a_drop_and_a_later_add_is_the_same_move(client, kind):  # noqa: F811
    """Each step alone looks harmless next to the one before it."""
    owner, bo, _ = approved(client, kind)
    whole, swapped = shape(kind), shape(kind, SWAPPED)
    without = {"columns": [x for x in whole["columns"] if x["name"] != "town"], "layout": dict(whole["layout"])}
    if kind == "fixed_width":
        without["layout"]["fields"] = [f for f in whole["layout"]["fields"] if f["name"] == "member_no"]
        without["columns"] = whole["columns"][:1]
    for body in (without, swapped):
        respec(client, bo, body)
        assert job(client, bo, "run")["state"] == "failed"
    assert not any(t.startswith("Person") for t in towns(owner))


def test_the_old_layout_opens_the_run_again(client):  # noqa: F811
    owner, bo, _ = approved(client, "fixed_width")
    respec(client, bo, shape("fixed_width", SWAPPED))
    back = shape("fixed_width")
    back["layout"]["fields"].reverse()  # the same places in another order read the same
    respec(client, bo, back)
    assert held(client, owner) is None and job(client, bo, "run")["state"] == "succeeded"


def test_the_way_through_is_a_card_that_shows_the_move(client):  # noqa: F811
    owner, bo, _ = approved(client, "fixed_width")
    # The export really changed: town now comes before the name.
    body = "".join(f"{a:<5}{c:<10}{b:<20}\n" for a, b, c in PEOPLE)
    up = client.post("/uploads", headers=bearer(bo), files=[("files", ("members.txt", body.encode(), "text/plain"))]).json()
    r = client.post(f"/workspaces/{SLUG}/sources/members/versions", headers=bearer(bo), json={"upload": f"{up['id']}/members.txt"})
    assert r.status_code == 201, r.text
    fields = [FIELDS[0], {"name": "town", "start": 5, "width": 10}, {"name": "full_name", "start": 15, "width": 20}]
    respec(client, bo, {"layout": {"encoding": "utf-8", "fields": fields}})
    assert job(client, bo, "run")["state"] == "failed"

    card = _card(client, bo, start_run(client, bo))
    was, now = (card["reads_changed"]["members"][k]["fields"] for k in ("was", "now"))
    assert was == FIELDS and now == fields
    assert decide(client, bo, card).status_code == 422          # who moved it cannot approve it
    assert job(client, bo, "run")["state"] == "failed"
    assert decide(client, owner, card).json()["run"]["state"] == "observed"
    assert held(client, owner) is None and job(client, bo, "run")["state"] == "succeeded"
    assert towns(owner) == {f"Lisbon{i}" for i in range(7)}
    # And the old way is now the one nobody approved.
    respec(client, bo, shape("fixed_width"))
    assert held(client, owner)


def test_a_card_says_nothing_about_a_file_that_is_read_as_before(client):  # noqa: F811
    _, bo, _ = approved(client, "csv")
    assert _card(client, bo, start_run(client, bo))["reads_changed"] == {}


def test_an_approval_is_not_spent_on_a_reading_that_is_gone(client):  # noqa: F811
    owner, bo, _ = approved(client, "csv")
    card = _card(client, owner, start_run(client, owner))
    respec(client, owner, shape("csv", SWAPPED))
    r = decide(client, bo, card)
    assert r.status_code == 422 and "how members is read changed" in r.json()["detail"]
    assert _card(client, owner, {"card_id": card["card_id"]})["decision"] is None
    assert decide(client, bo, card, "reject", reason="again").status_code == 200


def test_a_promotion_that_died_can_finish_and_the_run_still_waits(client, monkeypatch):  # noqa: F811
    owner, bo, _ = approved(client, "csv")
    card = _card(client, owner, start_run(client, owner))
    with monkeypatch.context() as m:
        m.setattr(gate, "swap_models", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
        assert decide(client, bo, card).json()["run"]["state"] == "approved"
    respec(client, owner, shape("csv", SWAPPED))
    assert decide(client, bo, card).json()["run"]["state"] == "observed"
    assert job(client, owner, "run")["state"] == "failed"
    assert not any(t.startswith("Person") for t in towns(owner))


def test_declaring_a_column_of_a_file_with_a_header_needs_no_card(client):  # noqa: F811
    """The file names its own columns, so a type or a declared column moves nothing."""
    owner = signup(client, "ann@example.com", "Org Ann")
    bo = join_as(client, owner, "bo", "admin")
    d = _own_workspace(client, owner, {"members.csv": ("member_no,full_name,town\n" + FILES["csv"][1]).encode()})
    _promote_once(client, owner, bo)
    cols = yaml.safe_load((d / "workspace.yaml").read_text())["sources"][0]["columns"]
    respec(client, bo, {"columns": [{**x, "type": "varchar"} for x in cols]})
    assert held(client, owner) is None and job(client, bo, "run")["state"] == "succeeded"
    respec(client, bo, {"layout": {"delimiter": ",", "header": False, "encoding": "utf-8"}})
    assert held(client, owner)


def _rows(d: Path) -> list[dict]:
    return [json.loads(x) for x in (d / "bridge" / "idempotency.jsonl").read_text().splitlines()]


def test_a_promotion_from_before_readings_were_kept_holds_the_source(client):  # noqa: F811
    owner, bo, d = approved(client, "csv")
    rows = _rows(d)
    for r in rows:
        r["result"].pop("reads", None)
    (d / "bridge" / "idempotency.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert held(client, owner) and job(client, owner, "run")["state"] == "failed"
    card = _card(client, owner, start_run(client, owner))
    assert card["reads_changed"]["members"]["was"] is None
    assert decide(client, bo, card).json()["run"]["state"] == "observed"
    assert job(client, owner, "run")["state"] == "succeeded"


def test_a_record_that_cannot_be_read_loads_nothing(client):  # noqa: F811
    owner, _, d = approved(client, "csv")
    (d / "bridge" / "idempotency.jsonl").write_text("{oops\n")
    done = job(client, owner, "run")
    assert done["state"] == "failed" and "cannot be read, so I load nothing" in json.dumps(done["error"])


def test_a_run_keeps_the_models_it_was_checked_with(client, monkeypatch):  # noqa: F811
    """A promotion in the middle of a run would pair new SQL with a file read the old way."""
    owner, _, d = approved(client, "csv")
    real = wt._gate_drift

    def promoted_meanwhile(*a):
        model = next((d / "models" / "silver").glob("*.sql"))
        model.write_text("select member_no, full_name, full_name as town from bronze_members\n")
        return real(*a)
    monkeypatch.setattr(wt, "_gate_drift", promoted_meanwhile)
    assert job(client, owner, "run")["state"] == "succeeded"
    assert towns(owner) == {f"Lisbon{i}" for i in range(7)}


def test_a_workspace_nobody_approved_anything_in_runs_as_before(client):  # noqa: F811
    owner = signup(client, "ann@example.com", "Org Ann")
    _own_workspace(client, owner, {"members.csv": ("member_no,full_name,town\n" + FILES["csv"][1]).encode()})
    respec(client, owner, {"layout": {"delimiter": ",", "header": True, "encoding": "latin-1"}})
    assert held(client, owner) is None and job(client, owner, "run")["state"] == "succeeded"


def test_what_a_reading_is_made_of():
    csv = {"format": "csv", "layout": {}, "columns": COLUMNS}
    assert reading(csv) == {"format": "csv", "encoding": "utf-8", "delimiter": ",", "header": True}
    assert reading({**csv, "layout": {"header": False}})["names"] == ["member_no", "full_name", "town"]
    # An approval from before this field signed a hash without it.
    old = gate.Change(layer="silver", models={"a.sql": "select 1 as x"})
    assert "reads" in old.to_dict() and old.content_hash() == gate.Change.from_dict(
        {k: v for k, v in old.to_dict().items() if k != "reads"}).content_hash()
    assert gate.Change(layer="silver", models=old.models, reads={"a": reading(csv)}).content_hash() != old.content_hash()
