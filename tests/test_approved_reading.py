"""An approval is for a model and for the way its file is read.

The approved SQL masks a column by its name. Whoever moves the names in a source's layout
decides what that SQL reads, so one admin could put raw names into a column nobody masks,
with no SQL and no card. A run now loads a source only the way it was read when a person
approved its model.
"""
from __future__ import annotations

import json
import time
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
    assert done["state"] == "failed" and "another admin" in json.dumps(done["error"])
    assert "another admin" in held(client, owner)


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
    assert decide(client, bo, card).status_code == 422          # Bo asked for it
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
    assert done["state"] == "failed" and "cannot be read, so I change nothing" in json.dumps(done["error"])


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
    for layout in ({"encoding": "latin-1"}, {"delimiter": ";"}, {"header": False}):
        assert reading({**csv, "layout": layout}) != reading(csv)
    assert reading({**csv, "layout": {"encoding": "utf-8-sig"}}) == reading(csv)
    assert reading({**csv, "layout": {"encoding": "latin-1"}}) == reading({**csv, "layout": {"encoding": "iso-8859-1"}})
    assert reading({**csv, "layout": {"header": False}})["names"] == ["member_no", "full_name", "town"]
    # An approval from before this field signed a hash without it.
    old = gate.Change(layer="silver", models={"a.sql": "select 1 as x"})
    assert "reads" in old.to_dict() and old.content_hash() == gate.Change.from_dict(
        {k: v for k, v in old.to_dict().items() if k != "reads"}).content_hash()
    assert gate.Change(layer="silver", models=old.models, reads={"a": reading(csv)}).content_hash() != old.content_hash()


# ---------------------------------------------------------------- what the review of this got past

COLS = [{"name": n, "type": "string", "key": n == "member_no"} for n in ("member_no", "field_b", "field_c")]
MAIL = [(f"M{i:04d}", f"person{i}@mail.com", f"Lisbon{i % 7}") for i in range(60)]
SHORT = "".join(f"{a},{b},{c}\n" for a, b, c in MAIL[:3])


def _upload(c, who, text) -> str:
    made = c.post("/uploads", headers=bearer(who), files=[("files", ("members.csv", text.encode(), "text/csv"))]).json()
    return f"{made['id']}/members.csv"


def _next(c, who, text) -> None:
    r = c.post(f"/workspaces/{SLUG}/sources/members/versions", headers=bearer(who), json={"upload": _upload(c, who, text)})
    assert r.status_code == 201, r.text


def mail(c, order=(0, 1, 2)) -> tuple[dict, dict, Path]:
    """Column names that say nothing, so the mask follows the values, and a check that can stop bronze."""
    owner = signup(c, "ann@example.com", "Org Ann")
    bo = join_as(c, owner, "bo", "admin")
    ref = _upload(c, owner, "".join(",".join(r) + "\n" for r in MAIL))
    spec = {"kind": "workspace", "version": 1, "title": "Mail", "reconcile": [],
            "quality": [{"table": "bronze.members", "check": "row_count_min", "min": 10}],
            "sources": [{"name": "members", "upload": ref, "format": "csv", **by(order)}]}
    r = c.post("/workspaces", headers=bearer(owner), json={"from_upload": ref.split("/")[0], "slug": SLUG, "spec": spec})
    assert r.status_code == 201, r.text
    d = wt._existing(owner["org_id"], SLUG)
    (d / "policies.yaml").write_text(yaml.safe_dump(PERMIT))
    return owner, bo, d


def by(order) -> dict:
    return {"columns": [COLS[i] for i in order], "layout": {"delimiter": ",", "header": False, "encoding": "utf-8"}}


def mail_approved(c) -> tuple[dict, dict, Path]:
    owner, bo, d = mail(c)
    job(c, owner, "silver_draft")
    _promote_once(c, owner, bo)
    assert job(c, owner, "run")["state"] == "succeeded" and not leaked(owner)
    return owner, bo, d


def leaked(who) -> bool:
    con = Lakehouse(wt.load_workspace(who["org_id"], SLUG)).connect()
    return "@mail.com" in str(con.execute("select * from silver_members").fetchall())


def moved_card(c, who) -> dict:
    respec(c, who, by(SWAPPED))
    job(c, who, "silver_draft")
    return _card(c, who, start_run(c, who))


def test_who_moved_it_cannot_approve_the_move_for_somebody_else(client):  # noqa: F811
    owner, bo, _ = approved(client, "fixed_width")
    respec(client, bo, shape("fixed_width", SWAPPED))
    card = _card(client, owner, start_run(client, owner))
    assert card["chosen_by"] == [f"user:{bo['user_id']}"]
    assert decide(client, bo, card).status_code == 422
    # Two admins are not stuck: Bo asks, and Ann looks at it.
    card = _card(client, bo, start_run(client, bo))
    assert card["chosen_by"] == [] and decide(client, owner, card).json()["run"]["state"] == "observed"
    # From here on the move is approved, and Bo is no author of what comes next.
    respec(client, owner, shape("fixed_width"))
    card = _card(client, owner, start_run(client, owner))
    assert card["chosen_by"] == [] and decide(client, bo, card).json()["run"]["state"] == "observed"


def test_a_move_nobodys_name_is_on_is_approved_by_nobody(client):  # noqa: F811
    owner, bo, d = approved(client, "csv")
    spec = yaml.safe_load((d / "workspace.yaml").read_text())
    spec["sources"][0].update(shape("csv", SWAPPED))
    (d / "workspace.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
    card = _card(client, owner, start_run(client, owner))
    assert card["chosen_by"] == ["unknown"] and decide(client, bo, card).status_code == 422


@pytest.mark.parametrize("mode", ["append", "full"])
def test_new_sql_never_runs_over_rows_read_the_old_way(client, mode):  # noqa: F811
    """A check stops the new rows, and bronze still shows the old ones."""
    owner, bo, _ = mail_approved(client)
    assert decide(client, owner, moved_card(client, bo)).json()["run"]["state"] == "observed"
    _next(client, bo, SHORT)
    done = job(client, bo, "run", {"mode": mode})
    assert not leaked(owner)
    if mode == "append":  # a rebuild reads the old file again, the way that is approved now
        assert done["state"] == "failed" and "read another way" in json.dumps(done["error"])
    _next(client, bo, "".join(f"{a},{b},{c}\n" for a, b, c in MAIL[:50]))
    assert job(client, bo, "run", {"mode": mode})["state"] == "succeeded" and not leaked(owner)


def test_rows_from_before_the_first_approval_count_too(client):  # noqa: F811
    owner, bo, _ = mail(client, SWAPPED)
    assert job(client, bo, "run")["state"] == "succeeded"
    respec(client, bo, by((0, 1, 2)))
    job(client, bo, "silver_draft")
    _promote_once(client, bo, owner)
    _next(client, bo, SHORT)
    done = job(client, bo, "run")
    assert done["state"] == "failed" and "read another way" in json.dumps(done["error"])


def test_a_short_file_read_as_approved_keeps_the_last_good_rows(client):  # noqa: F811
    owner, bo, _ = mail_approved(client)
    _next(client, bo, SHORT)
    assert job(client, bo, "run")["state"] == "succeeded" and not leaked(owner)


def test_a_promotion_that_died_after_its_write_holds_the_source(client, monkeypatch):  # noqa: F811
    owner, bo, _ = mail_approved(client)
    card = moved_card(client, bo)
    with monkeypatch.context() as m:
        m.setattr(gate.BridgeStore, "append_outbox", lambda *_: (_ for _ in ()).throw(OSError(28, "disk full")))
        assert decide(client, owner, card).json()["run"]["state"] == "approved"
    respec(client, bo, by((0, 1, 2)))
    assert "did not finish" in held(client, bo) and job(client, bo, "run")["state"] == "failed"
    assert not leaked(owner)
    respec(client, bo, by(SWAPPED))
    assert decide(client, owner, card).json()["run"]["state"] == "observed" and held(client, bo) is None


@pytest.mark.parametrize("damage", ["gone", "torn"])
def test_a_missing_row_is_no_approval(client, damage):  # noqa: F811
    owner, bo, d = approved(client, "csv")
    path = d / "bridge" / "idempotency.jsonl"
    path.unlink() if damage == "gone" else path.write_text(path.read_text().rstrip("\n"))
    assert "no record" in held(client, bo) and job(client, bo, "run")["state"] == "failed"
    assert decide(client, bo, _card(client, owner, start_run(client, owner))).json()["run"]["state"] == "observed"
    assert held(client, bo) is None and job(client, bo, "run")["state"] == "succeeded"


def test_the_sources_page_opens_on_damage_and_says_so(client):  # noqa: F811
    owner, _, d = approved(client, "csv")
    path = d / "bridge" / "idempotency.jsonl"
    for bad in ("{oops\n", json.dumps({"key": 5, "result": {}}) + "\n"):
        path.write_text(bad)
        assert "cannot be read" in held(client, owner)
    path.unlink()
    (d / "policies.yaml").write_text("default: allow\n")
    assert client.get(f"/workspaces/{SLUG}/drift", headers=bearer(owner)).status_code == 200


def test_an_old_card_cannot_bring_an_old_reading_back(client):  # noqa: F811
    """The SQL is the same under both, so the old card looked harmless and named nobody."""
    owner, bo, _ = approved(client, "fixed_width")
    old = _card(client, owner, start_run(client, owner))
    respec(client, bo, shape("fixed_width", SWAPPED))
    assert decide(client, owner, _card(client, bo, start_run(client, bo))).json()["run"]["state"] == "observed"
    respec(client, bo, shape("fixed_width"))
    r = decide(client, bo, old)
    assert r.status_code == 422 and "would undo it" in r.json()["detail"]
    again = _card(client, owner, decide(client, bo, old, "reject", reason="old").json()["run"])
    assert again["chosen_by"] == [f"user:{bo['user_id']}"] and "members" in again["reads_changed"]
    assert decide(client, bo, again).status_code == 422 and job(client, bo, "run")["state"] == "failed"


def test_the_gate_itself_refuses_the_old_card(client, monkeypatch):  # noqa: F811
    """An approval saved before the other reading was approved does not count at the promotion."""
    owner, bo, d = approved(client, "fixed_width")
    old = _card(client, owner, start_run(client, owner))
    with monkeypatch.context() as m:
        m.setattr(gate, "swap_models", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
        assert decide(client, bo, old).json()["run"]["state"] == "approved"
    respec(client, bo, shape("fixed_width", SWAPPED))
    assert decide(client, owner, _card(client, bo, start_run(client, bo))).json()["run"]["state"] == "observed"
    with pytest.raises(gate.GateError, match="would undo it"):
        gate.promote(gate.BridgeStore(d / "bridge"), old["run_id"], PERMIT, live_dir=d / "models")
    assert decide(client, bo, old).status_code == 422
    assert decide(client, bo, old, "reject", reason="old").status_code == 200    # and it can be closed


def test_two_cards_of_one_reading_both_go_through(client):  # noqa: F811
    owner, bo, _ = approved(client, "fixed_width")
    cards = [_card(client, owner, start_run(client, owner)) for _ in range(2)]
    for card in cards:
        assert decide(client, bo, card).json()["run"]["state"] == "observed"


def test_two_admins_who_both_moved_it_have_a_way_out(client):  # noqa: F811
    owner, bo, _ = approved(client, "fixed_width")
    respec(client, bo, shape("fixed_width", SWAPPED))
    respec(client, owner, shape("fixed_width", (1, 0, 2)))
    refused = decide(client, bo, _card(client, owner, start_run(client, owner)))
    assert refused.status_code == 422 and "put the approved layout back first" in refused.json()["detail"]
    respec(client, owner, shape("fixed_width"))
    respec(client, bo, shape("fixed_width", SWAPPED))
    assert decide(client, owner, _card(client, bo, start_run(client, bo))).json()["run"]["state"] == "observed"


def test_two_admins_are_not_stuck_when_no_reading_is_on_record(client):  # noqa: F811
    owner, bo, d = approved(client, "fixed_width")
    (d / "bridge" / "idempotency.jsonl").unlink()
    respec(client, bo, shape("fixed_width", SWAPPED))
    respec(client, owner, shape("fixed_width"))
    card = _card(client, bo, start_run(client, bo))
    assert card["chosen_by"] == [f"user:{owner['user_id']}"]
    card = _card(client, owner, start_run(client, owner))
    assert decide(client, bo, card).json()["run"]["state"] == "observed"


@pytest.mark.parametrize("one_second", [False, True])
def test_rows_no_record_names_do_not_count_as_approved(client, monkeypatch, one_second):  # noqa: F811
    """A run that died after bronze. Then the old reading is approved again, and a check stops the next file.
    On a fast machine all of it fits in one second, and the dead run's id must not be used again."""
    if one_second:
        real = time.strftime
        monkeypatch.setattr(time, "strftime", lambda f, *a: "20261227104315" if f == "%Y%m%d%H%M%S" else real(f, *a))
    owner, bo, _ = mail_approved(client)
    assert decide(client, owner, moved_card(client, bo)).json()["run"]["state"] == "observed"
    with monkeypatch.context() as m:
        m.setattr(wt, "_record_runs", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
        assert job(client, bo, "run")["state"] == "failed"
    respec(client, bo, by((0, 1, 2)))
    job(client, bo, "silver_draft")
    assert decide(client, owner, _card(client, bo, start_run(client, bo))).json()["run"]["state"] == "observed"
    _next(client, bo, SHORT)
    done = job(client, bo, "run")
    assert not leaked(owner) and done["state"] == "failed" and "read another way" in json.dumps(done["error"])


def test_damaged_cards_are_said_and_load_nothing(client, monkeypatch):  # noqa: F811
    owner, bo, d = mail_approved(client)
    card = moved_card(client, bo)
    with monkeypatch.context() as m:
        m.setattr(gate.BridgeStore, "append_outbox", lambda *_: (_ for _ in ()).throw(OSError(28, "disk full")))
        decide(client, owner, card)
    for bad in ("{oops\n", ""):
        (d / "bridge" / "cards.jsonl").write_text(bad)
        assert "cannot be read" in held(client, owner)


def test_a_card_from_before_readings_were_kept_protects_nothing_by_itself(client):  # noqa: F811
    """It still matches its hash, so it can be approved. Its source then has no reading on record."""
    owner, bo, d = approved(client, "fixed_width")
    store = gate.BridgeStore(d / "bridge")
    (d / "bridge" / "idempotency.jsonl").unlink()
    old = _card(client, owner, start_run(client, owner))
    run = store.run(old["run_id"])
    run["change"].pop("reads")
    run["content_hash"] = run["evaluation"]["content_hash"] = gate.Change.from_dict(run["change"]).content_hash()
    store.put_run(run)
    old = {k: v for k, v in old.items() if k not in ("read_base", "reads_changed", "unfinished", "permit")}
    old["content_hash"] = run["content_hash"]
    store.append_card(old)
    assert decide(client, bo, old).json()["run"]["state"] == "observed"
    respec(client, bo, shape("fixed_width", SWAPPED))
    assert "no record" in held(client, bo) and job(client, bo, "run")["state"] == "failed"
    assert not any(t.startswith("Person") for t in towns(owner))


def test_a_newer_promotion_settles_one_nobody_can_finish(client, monkeypatch):  # noqa: F811
    """Bo asked, the promotion died after its write, and Bo left. That card refuses both answers."""
    from ironwright.bridge import gate_routes
    owner, bo, _ = mail_approved(client)
    cy = join_as(client, owner, "cy", "admin")
    card = moved_card(client, bo)
    with monkeypatch.context() as m:
        m.setattr(gate.BridgeStore, "append_outbox", lambda *_: (_ for _ in ()).throw(OSError(28, "disk full")))
        decide(client, owner, card)
    real = gate_routes.role_in
    monkeypatch.setattr(gate_routes, "role_in", lambda who, org: None if who == bo["user_id"] else real(who, org))
    assert decide(client, owner, card).status_code == 422 and "did not finish" in held(client, owner)
    fresh = _card(client, owner, start_run(client, owner))
    assert decide(client, cy, fresh).json()["run"]["state"] == "observed"
    assert held(client, owner) is None and job(client, owner, "run")["state"] == "succeeded" and not leaked(owner)


def test_the_run_board_says_when_the_record_is_damaged(client):  # noqa: F811
    owner, bo, d = approved(client, "csv")
    card = _card(client, owner, start_run(client, owner))
    (d / "bridge" / "idempotency.jsonl").write_text("{oops\n")
    answers = [decide(client, bo, card), decide(client, bo, card, "reject", reason="x"),
               client.post(f"{base()}/runs", headers=bearer(owner), json={})]
    assert all(r.status_code == 422 and "cannot be read" in r.json()["detail"] for r in answers)


def test_two_cards_that_both_move_it_the_same_way(client):  # noqa: F811
    owner, bo, _ = approved(client, "fixed_width")
    respec(client, bo, shape("fixed_width", SWAPPED))
    for card in [_card(client, bo, start_run(client, bo)) for _ in range(2)]:
        assert decide(client, owner, card).json()["run"]["state"] == "observed"


def test_before_any_approval_one_card_still_stops_another_reading(client):  # noqa: F811
    owner, bo, d = approved(client, "fixed_width")
    for f in ("runs", "cards.jsonl", "idempotency.jsonl"):  # as if nothing had been promoted here
        path = d / "bridge" / f
        [p.unlink() for p in path.iterdir()] if path.is_dir() else path.unlink()
    first = _card(client, owner, start_run(client, owner))
    respec(client, bo, shape("fixed_width", SWAPPED))
    second = _card(client, bo, start_run(client, bo))
    assert first["read_base"] == second["read_base"] == {}
    assert decide(client, owner, second).json()["run"]["state"] == "observed"
    respec(client, bo, shape("fixed_width"))
    r = decide(client, bo, first)
    assert r.status_code == 422 and "would undo it" in r.json()["detail"]


def _dies(monkeypatch, c, who, card, where, name) -> None:
    def full(*_a, **_k):
        raise OSError(28, "disk full")
    with monkeypatch.context() as m:
        m.setattr(where, name, full)
        assert decide(c, who, card).json()["run"]["state"] == "approved"


def test_a_promotion_from_before_its_last_try_settles_nothing(client, monkeypatch):  # noqa: F811
    """It was approved first, and it wrote its models after the other one was promoted."""
    owner, bo, _ = mail_approved(client)
    other, card = _card(client, bo, start_run(client, bo)), moved_card(client, bo)
    _dies(monkeypatch, client, owner, card, gate, "swap_models")
    respec(client, bo, by((0, 1, 2)))
    assert decide(client, owner, other).json()["run"]["state"] == "observed"
    _dies(monkeypatch, client, owner, card, gate.BridgeStore, "append_outbox")
    assert "did not finish" in held(client, bo) and job(client, bo, "run")["state"] == "failed"
    assert not leaked(owner)


def test_a_row_whose_run_never_said_promoted_is_not_the_newest_for_ever(client, monkeypatch):  # noqa: F811
    owner, bo, _ = mail_approved(client)
    first, real = _card(client, bo, start_run(client, bo)), gate.transition

    def dies(store, run_id, to, **k):
        if to == gate.State.PROMOTED:
            raise OSError(28, "disk full")
        return real(store, run_id, to, **k)
    with monkeypatch.context() as m:
        m.setattr(gate, "transition", dies)
        assert decide(client, owner, first).json()["run"]["state"] == "approved"
    _dies(monkeypatch, client, owner, moved_card(client, bo), gate.BridgeStore, "append_outbox")
    respec(client, bo, by((0, 1, 2)))
    assert "did not finish" in held(client, bo) and job(client, bo, "run")["state"] == "failed"
    assert not leaked(owner)
