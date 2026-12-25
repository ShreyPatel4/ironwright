"""Back, Forward and links in the console (#56), in a real headless browser.

The address names the view, after a #, so it works under any prefix and the server never
sees it. These tests press the browser's own Back button. The server is the real platform
app, over workspaces made from the retail example and an org of the caller's own.
"""
from __future__ import annotations

import re

import cookie_session
import pytest
from test_console_settings import PASSWORD, browser, console_dist, expect, stack  # noqa: F401

DOOR = "Enter the console"


@pytest.fixture()
def org(stack):  # noqa: F811
    """An org with two workspaces nobody has run yet. Every view opens on them, mostly empty."""
    owner = stack.signup()
    for name in ("north", "south"):
        make(stack, owner, name)
    return owner


def make(stack, who, name):  # noqa: F811
    """A workspace from an upload, through the same routes the wizard calls."""
    auth = {"Authorization": f"Bearer {who['token']}"}
    up = stack.http.post("/uploads", files={"files": ("orders.csv", b"order_id,total\n1,10\n2,20\n", "text/csv")},
                         headers=auth)
    assert up.status_code == 201, up.text
    upload = up.json()["id"]
    columns = [{"name": "order_id", "type": "integer", "key": True}, {"name": "total", "type": "integer"}]
    spec = {"kind": "workspace", "version": 1, "title": name, "sources": [
        {"name": "orders", "upload": f"{upload}/orders.csv", "format": "csv", "columns": columns,
         "layout": {"delimiter": ",", "header": True, "encoding": "utf-8"}}]}
    r = stack.http.post("/workspaces", headers=auth,
                        json={"from_upload": upload, "slug": name, "spec": spec})
    assert r.status_code == 201, r.text


def tab(browser, stack, session, path="", onboarded=True):  # noqa: F811
    context = browser.new_context()
    context.set_default_timeout(15_000)
    if onboarded:
        cookie_session.place(context, stack.base, session)
    elif session:
        context.add_cookies([{"name": cookie_session.COOKIE, "value": session["token"], "url": stack.base + "/",
                              "httpOnly": True, "secure": True, "sameSite": "Lax"}])
    page = context.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(f"{stack.base}/console/{path}")
    return page


def rail(page, label):
    return page.locator("nav.rail").get_by_role("button", name=label, exact=True)


def is_on(page, label, address):
    """The view is on screen, the rail agrees, and so does the address."""
    expect()(rail(page, label)).to_have_attribute("aria-current", "true")
    expect()(page).to_have_url(re.compile(re.escape(address) + "$"))


def card(page, name):
    return page.locator("button.card", has_text=name)


def test_back_and_forward_walk_the_views(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org)
    is_on(page, "Workspaces", "/console/#workspaces")
    card(page, "north").click()
    is_on(page, "Pipeline", "#w/north/pipeline")
    rail(page, "Ask").click()
    is_on(page, "Ask", "#w/north/ask")
    rail(page, "Audit").click()
    is_on(page, "Audit", "#w/north/audit")

    page.go_back()
    is_on(page, "Ask", "#w/north/ask")
    expect()(page.locator("main h2").first).to_have_text("Ask")
    page.go_forward()
    is_on(page, "Audit", "#w/north/audit")
    for _ in range(3):
        page.go_back()
    is_on(page, "Workspaces", "/console/#workspaces")
    expect()(card(page, "north")).to_be_visible()
    assert page.errors == []


def test_a_second_click_on_the_open_view_adds_no_step(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org, "#w/north/ask")
    is_on(page, "Ask", "#w/north/ask")
    rail(page, "Audit").click()
    rail(page, "Audit").click()
    rail(page, "Audit").click()
    page.go_back()
    is_on(page, "Ask", "#w/north/ask")


def test_back_crosses_from_one_workspace_to_another(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org, "#w/north/audit")
    is_on(page, "Audit", "#w/north/audit")
    page.locator("nav.rail select").select_option("south")
    is_on(page, "Pipeline", "#w/south/pipeline")
    page.go_back()
    is_on(page, "Audit", "#w/north/audit")
    expect()(page.locator("nav.rail select")).to_have_value("north")


def test_a_link_opens_its_view_in_a_new_browser(browser, stack, org):  # noqa: F811
    """Also in one that never saw the setup tour: whoever sent the link meant that view."""
    for onboarded in (True, False):
        page = tab(browser, stack, org, "#w/south/loads", onboarded=onboarded)
        is_on(page, "Loads", "#w/south/loads")
        expect()(page.locator("nav.rail select")).to_have_value("south")
        page.context.close()


def test_a_link_beats_the_view_this_browser_remembers(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org, "#w/north/ask")
    is_on(page, "Ask", "#w/north/ask")
    page.goto(f"{stack.base}/console/")  # no view named, so it opens the last one
    is_on(page, "Ask", "#w/north/ask")
    other = page.context.new_page()
    other.goto(f"{stack.base}/console/#w/south/audit")
    is_on(other, "Audit", "#w/south/audit")
    page.reload()
    is_on(page, "Ask", "#w/north/ask")


def test_a_link_waits_at_the_door(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, None, "#w/south/audit", onboarded=False)
    page.get_by_label("email").fill("owner@acme.test")
    page.get_by_label("password").fill(PASSWORD)
    page.get_by_role("button", name=DOOR).click()
    is_on(page, "Audit", "#w/south/audit")


def test_a_short_link_names_only_the_view(browser, stack, org):  # noqa: F811
    """/console/#ask, from the QA walk. With two workspaces and none remembered, I ask which."""
    page = tab(browser, stack, org, "#ask")
    expect()(page.locator("main")).to_contain_text("Pick a workspace to open Ask")
    card(page, "south").click()
    is_on(page, "Ask", "#w/south/ask")
    page.goto(f"{stack.base}/console/#audit")
    is_on(page, "Audit", "#w/south/audit")


def test_a_short_link_opens_your_only_workspace(browser, stack):  # noqa: F811
    owner = stack.signup()
    make(stack, owner, "only")
    page = tab(browser, stack, owner, "#ask")
    is_on(page, "Ask", "#w/only/ask")


def test_a_link_to_another_orgs_workspace_shows_nothing_of_it(browser, stack, org):  # noqa: F811
    """The same words as for a name that never existed, so a link cannot be used to ask."""
    b = stack.signup("other@b.test", "Other Org")
    said = []
    for name in ("north", "nowhere"):
        page = tab(browser, stack, b, f"#w/{name}/explorer")
        note = page.get_by_test_id("no-such-workspace")
        expect()(note).to_be_visible()
        said.append(note.inner_text().replace(name, "NAME"))
        expect()(page.locator("nav.rail .railgroup")).to_have_count(0)
        page.context.close()
    assert said[0] == said[1]


def test_a_workspace_made_after_the_page_loaded_opens_by_link(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org)
    is_on(page, "Workspaces", "#workspaces")
    make(stack, org, "late")
    page.evaluate("location.hash = '#w/late/sources'")  # not a view: its workspace opens on the first one
    is_on(page, "Pipeline", "#w/late/pipeline")


@pytest.mark.parametrize("junk", ["#w/%E0%A4%A/ask", "#nonsense", "#w/", "#invite=%E0%A4%A", "#__proto__",
                                  "#settings/nonsense"])
def test_a_broken_link_still_opens_the_console(browser, stack, org, junk):  # noqa: F811
    page = tab(browser, stack, org, junk)
    expect()(page.locator("h2").first).to_be_visible()
    assert page.errors == []


def test_settings_tabs_have_addresses(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org)
    rail(page, "Settings").click()
    is_on(page, "Settings", "#settings")
    page.get_by_role("tab", name="Usage").click()
    is_on(page, "Settings", "#settings/usage")
    page.get_by_role("tab", name="Audit").click()
    page.go_back()
    expect()(page.get_by_role("tab", name="Usage")).to_have_attribute("aria-selected", "true")
    page.reload()
    expect()(page.get_by_role("tab", name="Usage")).to_have_attribute("aria-selected", "true")
    page.go_back()
    expect()(page.get_by_role("tab", name="Members")).to_have_attribute("aria-selected", "true")
    page.go_back()
    is_on(page, "Workspaces", "#workspaces")


def test_a_link_to_a_tab_your_role_lacks_says_so(browser, stack, org):  # noqa: F811
    viewer = stack.join(org, "v@acme.test", "viewer")
    page = tab(browser, stack, viewer, "#settings/audit")
    expect()(page.get_by_role("tab", name="Usage")).to_have_attribute("aria-selected", "true")
    expect()(page.locator("main")).to_contain_text("needs the admin role")


def test_back_in_the_setup_wizard_goes_one_step_back(browser, stack):  # noqa: F811
    owner = stack.signup()
    page = tab(browser, stack, owner, onboarded=False)
    expect()(page.get_by_role("heading", name="Upload your files")).to_be_visible()
    expect()(page).to_have_url(re.compile("#setup/upload$"))
    page.get_by_label("Choose files").set_input_files(
        {"name": "orders.csv", "mimeType": "text/csv", "buffer": b"order_id,total\n1,10\n2,20\n"})
    page.get_by_role("button", name="Upload and profile").click()
    expect()(page.get_by_role("heading", name="Profile")).to_be_visible()
    page.get_by_role("button", name="Continue to Map").click(timeout=60_000)
    expect()(page.get_by_role("heading", name="Map")).to_be_visible()
    page.go_back()
    expect()(page.get_by_role("heading", name="Profile")).to_be_visible()
    page.go_back()
    expect()(page.get_by_role("heading", name="Upload your files")).to_be_visible()
    page.get_by_role("button", name="Go to the console").click()
    is_on(page, "Workspaces", "#workspaces")
    page.go_back()
    expect()(page.get_by_role("heading", name="Upload your files")).to_be_visible()


def test_a_link_cannot_skip_ahead_in_the_wizard(browser, stack):  # noqa: F811
    page = tab(browser, stack, stack.signup(), "#setup/ask")
    expect()(page.get_by_role("heading", name="Upload your files")).to_be_visible()
    expect()(page).to_have_url(re.compile("#setup/upload$"))


def test_an_upload_that_ends_after_you_left_does_not_pull_you_back(browser, stack):  # noqa: F811
    """The step moves on by itself when its call answers. By then you may be somewhere else."""
    page = tab(browser, stack, stack.signup(), "#setup")
    held = []
    page.route("**/uploads", lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    page.get_by_label("Choose files").set_input_files(
        {"name": "orders.csv", "mimeType": "text/csv", "buffer": b"order_id,total\n1,10\n"})
    page.get_by_role("button", name="Upload and profile").click()
    page.get_by_role("button", name="Go to the console").click()
    is_on(page, "Workspaces", "#workspaces")
    with page.expect_response(lambda r: r.url.endswith("/profile") and r.request.method == "POST"):
        held[0].continue_()
    page.wait_for_timeout(1000)
    is_on(page, "Workspaces", "#workspaces")


def test_sign_out_then_back_shows_the_door(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org, "#w/north/ask")
    is_on(page, "Ask", "#w/north/ask")
    rail(page, "Audit").click()
    page.get_by_text("sign out", exact=True).click()
    expect()(page.get_by_role("button", name=DOOR)).to_be_visible()
    assert "#" not in page.url  # the next person at this door starts at their own first screen
    page.go_back()
    expect()(page.get_by_role("button", name=DOOR)).to_be_visible()
    expect()(page.locator("nav.rail")).to_have_count(0)


def test_an_invite_is_not_left_in_the_history(browser, stack, org):  # noqa: F811
    r = stack.http.post(f"/orgs/{org['org_slug']}/invites", json={"email": "new@acme.test", "role": "member"},
                        headers={"Authorization": f"Bearer {org['token']}"})
    token = r.json()["token"]
    page = tab(browser, stack, None, f"#invite={token}", onboarded=False)
    page.get_by_label("choose a password").fill(PASSWORD)
    page.get_by_role("button", name="Join the org").click()
    expect()(page.get_by_role("button", name="Go to the console")).to_be_visible()
    assert token not in page.url
    page.get_by_role("button", name="Go to the console").click()
    is_on(page, "Workspaces", "#workspaces")
    page.go_back()
    expect()(page.get_by_role("button", name="Go to the console")).to_be_visible()
    assert token not in page.url


def test_a_link_that_leads_nowhere_offers_the_way_to_your_workspaces(browser, stack, org):  # noqa: F811
    page = tab(browser, stack, org, "#w/gone/pipeline")
    page.get_by_role("button", name="See your workspaces").click()
    is_on(page, "Workspaces", "#workspaces")
    expect()(card(page, "south")).to_be_visible()
