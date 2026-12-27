"""QA-03 (#53): reads of one workspace at the same time all answer.

Every read opens the ontology store, and opening it used to replace two macros, which is a
write to the catalog. Two at once conflicted and one answered 500. Demo packs are shared by
every org, so ordinary traffic hit it.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from ironwright.ontology.store import OntologyStore

THREADS = 12


def _open_together(path) -> Counter:
    gate = Barrier(THREADS)

    def one(_: int) -> str:
        gate.wait()
        try:
            store = OntologyStore(path)
            store.con.execute("select ont_id('t', 's', 'k'), src_key('t', 'i', 's')").fetchall()
            store.con.close()
            return "ok"
        except Exception as e:  # noqa: BLE001  the count of what went wrong is the test
            return type(e).__name__

    with ThreadPoolExecutor(THREADS) as pool:
        return Counter(pool.map(one, range(THREADS)))


@pytest.mark.parametrize("made_before", [True, False], ids=["a store that exists", "a first open"])
def test_opening_one_store_from_many_threads(tmp_path, made_before):
    for i in range(10):
        path = tmp_path / f"{i}.duckdb"
        if made_before:
            OntologyStore(path).con.close()
        assert _open_together(path) == {"ok": THREADS}


def test_opening_a_store_that_exists_writes_nothing(tmp_path):
    path = tmp_path / "o.duckdb"
    OntologyStore(path).con.close()
    before = path.read_bytes()
    OntologyStore(path).con.close()
    assert path.read_bytes() == before


def test_opening_a_lake_nobody_has_opened_from_many_threads(tmp_path, monkeypatch):
    """The catalog looks and then writes, so first opens at once used to lose that race."""
    from ironwright.lake import Lakehouse
    from ironwright.packs import load_pack

    for i in range(6):
        monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path / str(i)))
        pack = load_pack("banking_aml")
        pack.paths.ensure()
        gate = Barrier(THREADS)

        def one(_: int, gate=gate, pack=pack) -> list[str]:
            gate.wait()
            return Lakehouse(pack).tables()

        with ThreadPoolExecutor(THREADS) as pool:
            assert list(pool.map(one, range(THREADS))) == [[]] * THREADS


def test_parallel_reads_of_a_demo_pack_all_answer(tmp_path, monkeypatch):
    """The issue's own request mix, on a store with no lake behind it."""
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    from ironwright.packs import load_pack
    from ironwright.platform_api import create_platform_app

    OntologyStore(load_pack("banking_aml").paths.ensure().ontology_db).con.close()
    client = TestClient(create_platform_app(), raise_server_exceptions=False)
    paths = [f"/workspaces/banking_aml/{p}" for p in ("training/labels", "approvals", "ontology", "audit")] * 12
    with ThreadPoolExecutor(THREADS) as pool:
        got = Counter(pool.map(lambda p: client.get(p).status_code, paths))
    assert got == {200: len(paths)}


def test_a_catalog_that_cannot_open_is_not_tried_for_long(tmp_path, monkeypatch):
    import time

    from sqlalchemy.exc import OperationalError

    from ironwright.lake import Lakehouse
    from ironwright.packs import load_pack

    tried = []

    def slow_failure(self, pack, p) -> None:
        tried.append(1)
        time.sleep(1.1)
        raise OperationalError("select 1", {}, Exception("database is locked"))

    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    monkeypatch.setattr(Lakehouse, "_open", slow_failure)
    with pytest.raises(OperationalError):
        Lakehouse(load_pack("banking_aml"))
    assert len(tried) == 2
