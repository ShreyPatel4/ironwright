"""The fields of a fixed width file, set by a person, over HTTP and through a real run.

No rule can see where two text fields touch, or that a ten digit amount ends where an eight
digit date begins. Until the fields could be set, such a file could only be loaded wrong.
"""
from __future__ import annotations

import pytest
from test_silver_journey import SLUG, bearer, client, created, owner, path, silver_rows, start, work  # noqa: F401

from ironwright.ingest.profiler import profile_files
from ironwright.jobs.store import JobStore
from ironwright.jobs.worker import Worker

NAME = "LEDGER.dat"
ROWS = [("A001", "ANNBYRNE", "NE", "0000120050", "20260131"), ("A002", "BOBCHAN ", "SW", "0000099900", "20260201"),
        ("A003", "CATDIAZ ", "NE", "0000450000", "20260215"), ("A004", "DANEVANS", "MW", "0001200075", "20260228")]
RECORDS = "".join("".join(r) + "\n" for r in ROWS)
FIELDS = [{"name": n, "start": s, "width": w} for n, s, w in
          [("account", 0, 4), ("holder", 4, 8), ("region", 12, 2), ("cents", 14, 10), ("open_date", 24, 8)]]


def put(c, who, *files: tuple[str, str]) -> str:
    made = c.post("/uploads", headers=bearer(who), files=[("files", (n, t.encode())) for n, t in files])
    assert made.status_code == 201, made.text
    return made.json()["id"]


def profiled(c, who, upload_id: str, layouts: dict | None = None) -> dict:
    r = c.post(f"/uploads/{upload_id}/profile", headers=bearer(who), json={"layouts": layouts or {}})
    assert r.status_code == 202, r.text
    work(who["org_id"], r.json()["id"])
    return c.get(f"/uploads/{upload_id}/proposal", headers=bearer(who)).json()


def fields_of(proposal: dict, at: int = 0) -> list[dict]:
    return proposal["workspace"]["sources"][at]["layout"]["fields"]


def test_fields_a_person_set_reach_the_lake(client, owner):
    up = put(client, owner, (NAME, RECORDS))
    guess = fields_of(profiled(client, owner, up))
    assert guess != FIELDS, "the fixture has to be one my guess gets wrong"

    proposal = profiled(client, owner, up, {NAME: FIELDS})
    assert fields_of(proposal) == FIELDS
    types = {c["name"]: c["type"] for c in proposal["workspace"]["sources"][0]["columns"]}
    assert types["open_date"] == "date" and types["holder"] == "string"
    assert any(d["reason"] == "You set these fields." for d in proposal["decisions"])
    created(client, owner, up, proposal)
    start(client, owner, "run")
    got = silver_rows(owner, "select account, holder, region, cents::bigint, strftime(open_date, '%Y%m%d') from silver_ledger order by 1")
    assert got == [(a, h.strip(), r, int(c), d) for a, h, r, c, d in ROWS]


def test_a_file_i_read_as_one_text_column_can_be_cut(client, owner):
    text = "ANNNE\nBOBSW\nCATNE\nDANMW\n"
    up = put(client, owner, (NAME, text))
    first = profiled(client, owner, up)["workspace"]["sources"][0]
    assert first["format"] == "csv" and len(first["columns"]) == 1
    cut = [{"name": "who", "start": 0, "width": 3}, {"name": "region", "start": 3, "width": 2}]
    proposal = profiled(client, owner, up, {NAME: cut})
    assert proposal["workspace"]["sources"][0]["format"] == "fixed_width"
    created(client, owner, up, proposal)
    start(client, owner, "run")
    assert silver_rows(owner, "select who, region from silver_ledger order by 1") == [
        ("ANN", "NE"), ("BOB", "SW"), ("CAT", "NE"), ("DAN", "MW")]


def test_a_later_draft_keeps_the_fields(client, owner):
    """The silver_draft job profiles again. A guess there would name columns the source does not have."""
    up = put(client, owner, (NAME, RECORDS))
    created(client, owner, up, profiled(client, owner, up, {NAME: FIELDS}))
    before = client.get(path(), headers=bearer(owner)).json()["draft"]["sources"][0]
    start(client, owner, "silver_draft")
    after = client.get(path(), headers=bearer(owner)).json()["draft"]["sources"][0]
    assert "error" not in after and after["sql"] == before["sql"]


def test_one_files_fields_leave_the_other_files_alone(client, owner):
    up = put(client, owner, (NAME, RECORDS), ("OTHER.dat", RECORDS))
    guess = fields_of(profiled(client, owner, up), 1)
    proposal = profiled(client, owner, up, {NAME: FIELDS})
    assert fields_of(proposal, 0) == FIELDS and fields_of(proposal, 1) == guess
    assert proposal["layouts"] == {NAME: FIELDS}, "a second edit reads this to carry the first one along"
    assert profiled(client, owner, up)["layouts"] == {}


def bad(**change) -> list[dict]:
    return [{**FIELDS[0], **change}, *FIELDS[1:]]


@pytest.mark.parametrize("layouts, says", [
    ({NAME: []}, "at least one field"),
    ({NAME: bad(width=5)}, "overlap"),
    ({NAME: bad(name="holder")}, "declared twice"),
    ({NAME: bad(name="Bad Name")}, "plain name"),
    ({NAME: bad(width=0)}, "at least 1"),
    ({NAME: bad(start=-1)}, "at least 0"),
    ({NAME: bad(start="0")}, "whole number"),
    ({NAME: bad(note="x")}, "unknown key"),
    ({NAME: [*FIELDS[:4], {"name": "open_date", "start": 24, "width": 9}]}, "32 characters"),
    ({NAME: [{"name": f"f{i}", "start": i, "width": 1} for i in range(401)]}, "at most 400"),
    ({"nobody.dat": FIELDS}, "does not have"),
    ({"ragged.dat": FIELDS}, "do not share one length"),
])
def test_fields_that_cannot_be_used_are_refused_by_the_route_and_by_the_job(client, owner, layouts, says):
    up = put(client, owner, (NAME, RECORDS), ("ragged.dat", "a\nbb\nccc\ndddd\n"))
    r = client.post(f"/uploads/{up}/profile", headers=bearer(owner), json={"layouts": layouts})
    assert r.status_code == 422 and says in r.json()["detail"], r.text
    assert client.get(f"/uploads/{up}/proposal", headers=bearer(owner)).status_code == 404
    # POST /jobs takes params from anybody who may start a job, so the job asks again
    other = put(client, owner, (NAME, RECORDS))
    created(client, owner, other, profiled(client, owner, other))
    r = client.post("/jobs", headers=bearer(owner), json={"kind": "profile", "workspace": SLUG,
                                                         "params": {"upload_id": up, "layouts": layouts}})
    assert r.status_code == 200, r.text
    Worker(JobStore()).run_once(r.json()["id"])
    got = JobStore().get(owner["org_id"], r.json()["id"])
    assert got["state"] == "failed" and says in got["error"]
    assert client.get(f"/uploads/{up}/proposal", headers=bearer(owner)).status_code == 404


def test_a_page_loaded_before_the_fields_changed_cannot_create(client, owner):
    """The silver draft on the server follows the new fields, and the page still sends the old ones."""
    up = put(client, owner, (NAME, RECORDS))
    old = profiled(client, owner, up)
    profiled(client, owner, up, {NAME: FIELDS})
    r = client.post("/workspaces", headers=bearer(owner), json={"from_upload": up, "slug": "acme-claims", "spec": old["workspace"],
                                                              "silver": {"declined": [], "renames": {}}})
    assert r.status_code == 422 and "Open Map again" in r.json()["detail"]


def test_the_lines_are_the_records_as_they_are(client, owner):
    up = put(client, owner, (NAME, "HDR20260301\n" + RECORDS + "TRL00000004\n"), ("ragged.dat", "a\nbb\nccc\ndddd\n"))
    got = client.get(f"/uploads/{up}/lines", params={"file": NAME}, headers=bearer(owner)).json()
    assert got == {"file": NAME, "length": 32, "lines": RECORDS.splitlines()}
    assert client.get(f"/uploads/{up}/lines", params={"file": "ragged.dat"}, headers=bearer(owner)).json()["length"] == 0
    assert client.get(f"/uploads/{up}/lines", headers=bearer(owner)).status_code == 422
    for name in ("nobody.dat", "manifest.json", "../manifest.json"):
        assert client.get(f"/uploads/{up}/lines", params={"file": name}, headers=bearer(owner)).status_code == 404


def test_a_row_of_names_is_still_seen_and_the_set_names_win():
    text = "ACCTHOLDER  RGAMOUNT    OPENED  \n" + RECORDS
    f = profile_files([(NAME, text.encode())], layouts={NAME: FIELDS})["files"][0]
    assert f["layout"]["header"] is True and f["rows"] == 4
    assert [c["name"] for c in f["columns"]] == [x["name"] for x in FIELDS]


def test_a_file_with_its_blanks_trimmed_loses_no_row_to_a_later_draft(client, owner):
    """Lines of the usual length alone made `holder` look unique, and silver kept one row per holder."""
    rows = [(500, "BOBBY"), (500, "CLARA"), (700, "DAVID"), (700, "ELLEN"), (100, "ANN"), (200, "ANN"), (300, "ANN"),
            (10, "JO"), (20, "JO"), (30, "CATHERINE"), (40, "CATHERINE")]
    up = put(client, owner, ("PAY.dat", "".join(f"{c:06d}{n}\n" for c, n in rows)))
    fields = [{"name": "cents", "start": 0, "width": 6}, {"name": "holder", "start": 6, "width": 10}]
    spec = {"kind": "workspace", "version": 1, "title": "t", "quality": [], "reconcile": [], "sources": [
        {"name": "pay", "upload": f"{up}/PAY.dat", "format": "fixed_width", "layout": {"fields": fields},
         "columns": [{"name": "cents", "type": "bigint"}, {"name": "holder", "type": "string"}]}]}
    r = client.post("/workspaces", headers=bearer(owner), json={"from_upload": up, "slug": SLUG, "spec": spec})
    assert r.status_code == 201, r.text
    start(client, owner, "silver_draft")
    r = client.post(path(), headers=bearer(owner), json={"declined": [], "renames": {}})
    assert r.status_code == 200, r.text
    start(client, owner, "run")
    assert silver_rows(owner, "select count(*), sum(cents) from silver_pay") == [(11, sum(c for c, _ in rows))]


def test_a_key_has_to_hold_in_every_row_and_not_only_in_the_profiled_ones(client, owner):
    """One short line in ten is left out of the profile, and it repeats a value of another line."""
    rows = [f"{n:<6}{v:04d}" for n, v in [("ANN", 1), ("BOB", 1), ("CAT", 2), ("DAN", 2), ("EVE", 3), ("FAY", 3),
                                         ("GUS", 4), ("HAL", 4), ("IDA", 5), ("JON", 5)]]
    rows.insert(5, "ANN   77")
    up = put(client, owner, (NAME, "".join(r + "\n" for r in rows)))
    cut = [{"name": "who", "start": 0, "width": 6}, {"name": "amount", "start": 6, "width": 4}]
    source = profiled(client, owner, up, {NAME: cut})["silver"]["sources"][0]
    assert source["rows_out"] == 11, source["key_reason"]


def test_a_file_with_a_comma_in_each_line_can_be_cut_too(client, owner):
    text = "SMITH,J 0100\nJONES,K 0200\nBAKER,L 0300\nADAMS,M 0400\n"
    up = put(client, owner, (NAME, text), ("notes.csv", "id,name\n10,anna\n20,bert\n30,carl\n"))
    proposal = profiled(client, owner, up)
    assert proposal["workspace"]["sources"][0]["format"] == "csv"
    assert proposal["by_position"] == [NAME]


def test_a_title_and_a_closing_note_are_still_no_records(client, owner):
    up = put(client, owner, (NAME, "LEDGER EXTRACT MARCH\n" + RECORDS + "4 RECORDS WRITTEN\n"))
    proposal = profiled(client, owner, up, {NAME: FIELDS})
    assert proposal["records"]["ledger"] == {"skip_header": 1, "skip_footer": 1}


def test_one_long_line_costs_no_more_than_its_length():
    """Padding every line to the longest made this small file nine gigabytes of text."""
    import tracemalloc
    text = "".join("x" * (4 + n % 7) + "\n" for n in range(9000)) + "y" * 1_000_000 + "\n"
    tracemalloc.start()
    f = profile_files([(NAME, text.encode())], loaded=True, layouts={NAME: FIELDS[:2]})["files"][0]
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert f["rows"] >= 9000 and peak < 100 * 1024 ** 2


def test_short_records_in_a_wide_csv_cost_no_more_than_their_length():
    import tracemalloc
    wide = "\n".join(",".join("1" * 5000) for _ in range(40))
    # as many short records as fit without one width being more common than the wide one
    short = "\n".join(",".join("2" * n) for n in range(2, 150) for _ in range(30))
    tracemalloc.start()
    f = profile_files([("wide.csv", f"{wide}\n{short}\n{wide}\n".encode())])["files"][0]
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert f["bad_rows"]["count"] == 148 * 30 and peak < 100 * 1024 ** 2


@pytest.mark.parametrize("name, lines, layouts", [
    ("LEDGER.csv", ["who,amount", *(f"{w},{i}" for i, w in enumerate("ann bob cat dan eve".split())),
                    "ann,77,x", *(f"{w},{i}" for i, w in enumerate("fay gus hal ida jon".split()))], None),
    (NAME, ["ANN   0001", "BOB   0001", "CAT   0002", "DAN   0002", "EVE   0003", "      77", "FAY   0003", "GUS   0004",
            "HAL   0004", "IDA   0005", "JON   0005"],
     {NAME: [{"name": "who", "start": 0, "width": 6}, {"name": "amount", "start": 6, "width": 4}]}),
])
def test_a_record_left_out_of_the_profile_can_still_disprove_a_key(client, owner, name, lines, layouts):
    up = put(client, owner, (name, "\n".join(lines) + "\n"))
    source = profiled(client, owner, up, layouts)["silver"]["sources"][0]
    assert source["rows_out"] == 11, source["key_reason"]
