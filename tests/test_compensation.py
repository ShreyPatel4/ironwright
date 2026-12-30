"""A legacy system refuses a write. Nothing the action did may stay behind.

An action can edit objects and create one. The outbox worker always put the edits back, and
left the created object standing, so the platform showed an open store task no store ever got.
"""
from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

from ironwright.cli import main
from ironwright.ontology.runtime import Ontology
from ironwright.packs import load_pack
from ironwright.tracing import Tracer

MANAGER = "user:category.manager.1"
REFUSING_STORE = "0108"  # packs/retail/pack.yaml, writeback.reject_when


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as m:
        m.setenv("IRONWRIGHT_DATA", str(tmp_path_factory.mktemp("compensation")))
        for stage in ("generate", "migrate", "ontology"):
            main([stage, "--pack", "retail"])
        yield


@pytest.fixture
def ont(data) -> Iterator[Ontology]:
    o = Ontology(load_pack("retail"), Tracer(None))
    yield o
    o.store.con.close()


def _count(ont: Ontology, table: str, where: str, *args: str) -> int:
    return ont.store.con.execute(f"select count(*) from {table} where {where}", list(args)).fetchone()[0]


def _store_task(ont: Ontology, store_nbr: str, item_offset: int) -> tuple[dict, dict[str, int]]:
    store = ont.store.con.execute("select ont_id('Store', 'mainframe', ?)", [store_nbr]).fetchone()[0]
    item = ont.store.list("Item", 1, item_offset)[0]["_id"]
    res = ont.act("flag_compliance_gap", {"item_id": item, "store_id": store}, actor=MANAGER)
    assert res["status"] == "applied_pending_sync", res
    assert ont.store.get("StoreTask", res["created"]["id"])["status"] == "OPEN"
    return res, ont.deliver_outbox()


def test_a_refused_write_takes_back_the_object_it_created(ont):
    res, counts = _store_task(ont, REFUSING_STORE, 0)
    task = res["created"]["id"]
    assert counts == {"delivered": 0, "failed_compensated": 1}
    assert ont.store.get("StoreTask", task) is None
    assert ont.store.find_type(task) is None
    assert _count(ont, "links", "from_id = ? or to_id = ?", task, task) == 0


def test_the_record_still_says_what_happened(ont):
    res, _ = _store_task(ont, REFUSING_STORE, 1)
    task = res["created"]["id"]
    status, objects, after = ont.store.con.execute(
        "select status, objects, after from audit_log where action_run = ? order by seq desc limit 1",
        [res["action_run"]]).fetchone()
    assert status == "compensated"
    assert {"type": "StoreTask", "id": task} in json.loads(objects)
    assert json.loads(after) == {task: None}
    assert ont.store.verify_audit_chain()

    history = ont.store.con.execute("select version, changed_by, ts from object_history where id = ? order by version",
                                    [task]).fetchall()
    assert [(v, by) for v, by, _ in history] == [(1, MANAGER), (2, "compensation")]
    created, removed = history[0][2], history[1][2]
    assert ont.store.get_asof("StoreTask", task, created)["status"] == "OPEN"
    assert ont.store.get_asof("StoreTask", task, removed) is None


def test_the_same_request_again_hears_of_the_refusal_and_files_nothing(ont):
    res, _ = _store_task(ont, REFUSING_STORE, 5)
    params = json.loads(ont.store.con.execute("select params from audit_log where action_run = ? order by seq limit 1",
                                              [res["action_run"]]).fetchone()[0])
    again = ont.act("flag_compliance_gap", params, actor=MANAGER)
    assert again["replayed"] and again["status"] == "compensated" and again["created"] is None
    assert "store_ops refused" in again["reason"]
    assert ont.deliver_outbox() == {"delivered": 0, "failed_compensated": 0}
    fresh = ont.act("flag_compliance_gap", params, actor=MANAGER, idempotency_key="second try")
    assert fresh["status"] == "applied_pending_sync" and not fresh.get("replayed")
    ont.deliver_outbox()


def test_a_delivered_write_keeps_the_object(ont):
    ont.pack.spec["writeback"]["transient_failure_rate"] = 0  # or three timeouts in a row refuse it, now and then
    res, counts = _store_task(ont, "0107", 2)
    assert counts == {"delivered": 1, "failed_compensated": 0}
    assert ont.store.get("StoreTask", res["created"]["id"])["status"] == "OPEN"


def test_links_to_the_created_object_go_with_it_and_other_links_stay(ont):
    store = ont.store.con.execute("select ont_id('Store', 'mainframe', ?)", [REFUSING_STORE]).fetchone()[0]
    item = ont.store.list("Item", 1, 3)[0]["_id"]
    before = _count(ont, "links", "true")
    res = ont.act("flag_compliance_gap", {"item_id": item, "store_id": store}, actor=MANAGER)
    task = res["created"]["id"]
    ont.store.con.execute("insert into links values ('task_for', 'StoreTask', ?, 'Store', ?, '{}')", [task, store])
    ont.deliver_outbox()
    assert _count(ont, "links", "true") == before


def test_an_edit_is_still_put_back(ont):
    """What the worker did before this: the edited object gets its old values again."""
    edit = next(a for a, d in ont.spec["actions"].items() if d.get("edits"))
    item = ont.store.list("Item", 1, 4)[0]["_id"]
    was = ont.store.get("Item", item)
    ont.pack.spec["writeback"]["down_systems"] = ["item_master_queue"]
    ont.spec["actions"][edit] = {**ont.spec["actions"][edit],
                                 "side_effect": {"system": "item_master_queue", "payload": {"item": "params.item_id"}}}
    res = ont.act(edit, {"item_id": item}, actor=MANAGER)
    assert res["status"] == "applied_pending_sync", res
    assert ont.store.get("Item", item)["_pending_sync"]
    assert ont.deliver_outbox()["failed_compensated"] == 1
    now = ont.store.get("Item", item)
    assert {k: v for k, v in now.items() if k != "_version"} == {k: v for k, v in was.items() if k != "_version"}
