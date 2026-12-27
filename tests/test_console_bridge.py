"""The run board and the approval card, in a real headless browser, with no route stubbed.

Real here: the built console, sessions with the door closed, the gate, the job queue and a
worker on its own thread. Set up through the routes: the upload, the profile job and the
workspace. Nothing is written to a workspace by hand: the permit is given on the board.
"""
from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
from test_console_ask import (  # noqa: F401
    browser,
    console_dist,
    open_console,
    serve,
    signup,
    view,
)

from ironwright import workspaces_tenant as wt

UPLOADS = Path(__file__).parent / "fixtures" / "tenant_ws" / "uploads" / "fixture"
PASSWORD = "correct-horse-9"
SLUG = "acme-claims"


@pytest.fixture()
def hosted(console_dist, tmp_path, monkeypatch):  # noqa: F811
    yield from serve(monkeypatch, tmp_path, "bridge")


def h(who: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {who['token']}"}


def admin_of(base: str, owner: dict) -> dict:
    made = httpx.post(f"{base}/orgs/{owner['org_slug']}/invites", headers=h(owner), timeout=30,
                      json={"email": "bo@example.com", "role": "admin"})
    assert made.status_code == 201, made.text
    got = httpx.post(f"{base}/auth/accept-invite", timeout=30,
                     json={"token": made.json()["token"], "password": PASSWORD})
    assert got.status_code in (200, 201), got.text
    return got.json()


def workspace(base: str, owner: dict) -> str:
    files = [("files", (f.name, f.read_bytes(), "text/csv")) for f in sorted(UPLOADS.glob("*.csv"))]
    made = httpx.post(f"{base}/uploads", headers=h(owner), files=files, timeout=30)
    assert made.status_code == 201, made.text
    upload = made.json()["id"]
    job = httpx.post(f"{base}/uploads/{upload}/profile", headers=h(owner), timeout=30).json()
    deadline = time.monotonic() + 60
    while httpx.get(f"{base}/jobs/{job['id']}", headers=h(owner), timeout=30).json()["state"] != "succeeded":
        assert time.monotonic() < deadline, "the profile job did not finish"
        time.sleep(0.2)
    proposal = httpx.get(f"{base}/uploads/{upload}/proposal", headers=h(owner), timeout=30).json()
    r = httpx.post(f"{base}/workspaces", headers=h(owner), timeout=30, json={
        "from_upload": upload, "slug": SLUG, "spec": proposal["workspace"],
        "silver": {"declined": [], "renames": {}}})
    assert r.status_code == 201, r.text
    return proposal["workspace"]["title"]


def permit(base: str, who: dict) -> None:
    r = httpx.post(f"{base}/workspaces/{SLUG}/bridge/permits", headers=h(who), timeout=30,
                   json={"layer": "silver", "allow": True})
    assert r.status_code == 200 and r.json()["allowed"], r.text


def open_board(page, title: str) -> None:
    page.locator(".card", has_text=title).first.click()
    view(page, "Run board")


def test_a_change_waits_on_the_card_and_a_second_admin_promotes_it(browser, hosted):  # noqa: F811
    owner = signup(hosted, "ann")
    admin = admin_of(hosted, owner)
    title = workspace(hosted, owner)
    models = wt._existing(owner["org_id"], SLUG) / "models" / "silver"
    before = {p.name: p.read_text() for p in models.glob("*.sql")}

    page = open_console(browser, hosted, owner)
    open_board(page, title)
    page.get_by_role("button", name="Draft silver from the silver draft").click()
    card = page.get_by_role("region", name="approval card")
    card.wait_for()
    assert "Promotion into silver" in card.inner_text()
    scores = card.locator("table").first
    compliance = scores.locator("tr", has_text="compliance")
    assert "pass" in compliance.inner_text() and "masked policies.holder" in compliance.inner_text()
    assert "Jos" not in card.inner_text()
    board = page.get_by_role("table", name="run board")
    assert "1 retries" in board.inner_text() and "1 escalations" in board.inner_text()

    # No permit yet, so nobody can approve. The screen says why, and gives it.
    approve = card.get_by_role("button", name="Approve")
    assert approve.is_disabled() and "does not permit this promotion yet" in card.inner_text()
    ask = page.get_by_role("region", name="permit for silver")
    assert "not permitted" in ask.inner_text()
    assert "permit agent:silver-builder action:bridge.promote.silver" in ask.inner_text()
    ask.get_by_role("button", name="Permit it").click()
    ask.get_by_role("button", name="Take the permit back").wait_for()
    page.wait_for_function("() => ![...document.querySelectorAll('button')].find((b) => b.textContent === 'Approve').disabled")

    approve.click()
    page.locator(".err").last.wait_for()
    assert "requester cannot approve" in page.locator(".err").last.inner_text()
    assert {p.name: p.read_text() for p in models.glob("*.sql")} == before
    page.context.close()

    page = open_console(browser, hosted, admin)
    open_board(page, title)
    page.get_by_role("table", name="queue").get_by_role("button", name="Open card").click()
    page.get_by_role("region", name="approval card").get_by_role("button", name="Approve").click()
    page.get_by_text("is observed").wait_for()
    page.get_by_text("Queue empty. Nothing is waiting.").wait_for()  # the board loads again after the decision
    policies = next(models.glob("*policies.sql")).read_text()
    assert "sha256" in policies

    view(page, "Audit")
    log = page.get_by_role("table", name="pipeline changes")
    log.wait_for()
    assert "given" in log.inner_text() and "promoted" in log.inner_text()
    page.context.close()


def test_the_permit_can_be_taken_back_on_screen(browser, hosted):  # noqa: F811
    owner = signup(hosted, "ann")
    title = workspace(hosted, owner)
    permit(hosted, owner)
    page = open_console(browser, hosted, owner)
    open_board(page, title)
    ask = page.get_by_role("region", name="permit for silver")
    ask.get_by_role("button", name="Take the permit back").click()
    ask.get_by_role("button", name="Permit it").wait_for()
    assert not (wt._existing(owner["org_id"], SLUG) / "policies.yaml").read_text().count("bridge-promote")
    page.context.close()


def test_an_approval_that_did_not_finish_can_be_tried_again_on_screen(browser, hosted, monkeypatch):  # noqa: F811
    from ironwright.bridge import gate

    owner = signup(hosted, "ann")
    admin = admin_of(hosted, owner)
    title = workspace(hosted, owner)
    permit(hosted, owner)
    r = httpx.post(f"{hosted}/workspaces/{SLUG}/bridge/runs", headers=h(owner), json={}, timeout=60)
    assert r.status_code == 201, r.text
    page = open_console(browser, hosted, admin)
    open_board(page, title)
    page.get_by_role("table", name="queue").get_by_role("button", name="Open card").click()
    card = page.get_by_role("region", name="approval card")
    with monkeypatch.context() as m:
        m.setattr(gate, "swap_models", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
        card.get_by_role("button", name="Approve").click()
        page.get_by_text("the promotion did not finish").wait_for()
    row = page.get_by_role("table", name="queue")
    row.get_by_text("approved, not finished").wait_for()  # the board loads again after the decision
    row.get_by_role("button", name="Open card").click()
    card.get_by_role("button", name="Try again").wait_for()
    assert card.get_by_role("button", name="Approve").count() == 0
    assert card.get_by_role("button", name="Reject").count() == 1
    card.get_by_role("button", name="Try again").click()
    page.get_by_text("is observed").wait_for()
    page.context.close()


def test_a_new_dataset_waits_for_a_card_once_silver_was_approved(browser, hosted, tmp_path):  # noqa: F811
    owner = signup(hosted, "ann")
    admin = admin_of(hosted, owner)
    title = workspace(hosted, owner)
    permit(hosted, owner)
    run = httpx.post(f"{hosted}/workspaces/{SLUG}/bridge/runs", headers=h(owner), json={}, timeout=60).json()
    card = httpx.get(f"{hosted}/workspaces/{SLUG}/bridge/cards/{run['card_id']}", headers=h(owner), timeout=30).json()
    done = httpx.post(f"{hosted}/workspaces/{SLUG}/bridge/cards/{run['card_id']}/decide", headers=h(admin), timeout=60,
                      json={"decision": "approve", "content_hash": card["content_hash"], "reason": ""})
    assert done.json()["run"]["state"] == "observed", done.text
    models = wt._existing(owner["org_id"], SLUG) / "models" / "silver"
    live = {p.name: p.read_text() for p in models.glob("*.sql")}

    people = tmp_path / "people.csv"
    people.write_text("person_id,holder_name\nH-1,Ana Reyes\nH-2,Bo Lind\n")
    page = open_console(browser, hosted, owner)
    page.locator(".card", has_text=title).first.click()
    view(page, "Sources")
    add = page.get_by_label("add another dataset")
    add.get_by_label("Choose files for a new dataset").set_input_files(str(people))
    add.get_by_role("button", name="Upload and profile").click()
    add.get_by_role("button", name="Add to this workspace").click()
    said = page.get_by_role("region", name="new silver waits for approval")
    said.wait_for()
    assert "without a card" in said.inner_text()
    said.get_by_text("succeeded").wait_for()   # the draft the next run carries
    assert {p.name: p.read_text() for p in models.glob("*.sql")} == live

    view(page, "Run board")
    page.get_by_role("button", name="Draft silver from the silver draft").click()
    waiting = page.get_by_role("region", name="approval card")
    waiting.wait_for()
    assert "people" in waiting.inner_text() and "Ana Reyes" not in waiting.inner_text()
    page.context.close()


def test_a_file_read_another_way_waits_for_a_card_that_shows_it(browser, hosted):  # noqa: F811
    owner = signup(hosted, "ann")
    admin = admin_of(hosted, owner)
    title = workspace(hosted, owner)
    permit(hosted, owner)
    at = f"{hosted}/workspaces/{SLUG}"
    run = httpx.post(f"{at}/bridge/runs", headers=h(owner), json={}, timeout=60).json()
    card = httpx.get(f"{at}/bridge/cards/{run['card_id']}", headers=h(owner), timeout=30).json()
    done = httpx.post(f"{at}/bridge/cards/{run['card_id']}/decide", headers=h(admin), timeout=60,
                      json={"decision": "approve", "content_hash": card["content_hash"], "reason": ""})
    assert done.json()["run"]["state"] == "observed", done.text
    r = httpx.post(f"{at}/sources/claims/spec", headers=h(admin), timeout=30,
                   json={"layout": {"delimiter": ",", "header": False, "encoding": "utf-8"}})
    assert r.status_code == 200, r.text

    page = open_console(browser, hosted, owner)
    page.locator(".card", has_text=title).first.click()
    view(page, "Sources")
    source = page.get_by_role("region", name="source claims")
    source.get_by_text("waits for approval").wait_for()
    source.get_by_role("button", name="Draft its silver again").click()
    source.get_by_text("succeeded").wait_for()
    assert page.get_by_role("button", name="Run the pipeline").is_disabled()
    assert page.get_by_role("region", name="source policies").get_by_text("waits for approval").count() == 0

    view(page, "Run board")
    page.get_by_role("button", name="Draft silver from the silver draft").click()
    read = page.get_by_role("region", name="how the files are read")
    read.wait_for()
    said = read.inner_text()
    assert "claims" in said and "policies" not in said
    assert [read.locator("tr", has_text="header").first.locator("td").nth(i).inner_text() for i in (1, 2)] == ["true", "false"]
    assert "position 1" in said and "delimiter" not in said
    page.context.close()
