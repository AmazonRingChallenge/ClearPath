"""How ClearPath looks on a device, installing it, guided setup and the live home page."""

import re
import time

import pytest
from test_history import add_finding
from test_walking_routes import CAMERA, Home, save

from clearpath import pages
from clearpath.pages import SETUP_COOKIE, STATIC_DIR, VIEW_COOKIE, View, read_view
from clearpath.store import AlertSettings


@pytest.fixture
def home():
    return Home()


def html_tag(page) -> str:
    return page.text.split("<html", 1)[1].split(">", 1)[0]


# ── Display ───────────────────────────────────────────────────────────────


def test_choices_are_remembered_and_used_on_every_page(home):
    browser = home.browser()  # no sign-in needed
    assert 'data-theme="dark" data-text="normal" data-layout="full"' in html_tag(browser.get("/"))
    saved = browser.post("/display", data={"theme": "light", "text": "large", "layout": "full"}, follow_redirects=False)
    cookie = saved.headers["set-cookie"].lower()
    assert saved.status_code == 303 and "max-age=31536000" in cookie and "secure" in cookie
    for path in ("/", "/display", "/install", "/history"):
        assert 'data-theme="light" data-text="large"' in html_tag(browser.get(path)), path
    assert browser.get("/display").text.count(" checked>") == 4  # and the language
    # One person's choice never shows up for the next request.
    assert 'data-theme="dark"' in html_tag(home.browser().get("/"))


@pytest.mark.parametrize("cookie", ["", "light", '"><script>.x.y', "light.huge.simple.more", "...."])
def test_a_strange_cookie_falls_back(home, cookie):
    view = read_view(cookie)
    assert view.theme in ("dark", "light") and view.text == "normal" and view.layout in ("full", "simple")
    page = home.browser().get("/", headers={"Cookie": f"{VIEW_COOKIE}={cookie}"})
    assert page.status_code == 200 and "<script>.x" not in page.text
    assert View().cookie == "dark.normal.full"


def test_simple_view_has_no_menu_but_a_way_home(home):
    jane = home.link("jane")
    jane.post("/display", data={"theme": "dark", "text": "normal", "layout": "simple"})
    front, history = jane.get("/").text, jane.get("/history").text
    assert 'class="tabs"' not in front + history
    assert 'href="/">' in history and "Text size and display" in front


# ── Installing ────────────────────────────────────────────────────────────


def test_the_manifest_names_icons_that_exist(home):
    browser = home.browser()
    page = browser.get("/")
    assert 'rel="manifest" href="/manifest.webmanifest"' in page.text
    assert "manifest-src 'self'" in page.headers["content-security-policy"]
    res = browser.get("/manifest.webmanifest")
    manifest = res.json()
    assert res.headers["content-type"].startswith("application/manifest+json")
    assert manifest["display"] == "standalone" and manifest["start_url"] == "/"
    for entry in manifest["icons"]:
        assert browser.get(entry["src"]).status_code == 200
        assert (STATIC_DIR / entry["src"].removeprefix("/static/")).is_file()


def test_the_install_page_links_to_sign_in_codes_only_if_there_are_any(home):
    jane = home.link("jane")
    exists = jane.get("/device-code").status_code != 404
    assert ('href="/device-code"' in jane.get("/install").text) == exists
    assert "device-code" not in home.browser().get("/install").text


# ── Guided setup ──────────────────────────────────────────────────────────


def test_setup_from_start_to_finish(home):
    stranger, jane = home.browser(), home.link("jane")
    assert stranger.get("/setup").status_code == stranger.get("/setup/done").status_code == 401
    assert 'id="setup"' not in jane.get("/routes").text
    assert 'href="/routes">Start' in jane.get("/setup").text

    route = jane.get("/routes").text
    assert "Step 1 of 3" in route and 'class="tabs"' not in route and "setup.js" in route
    assert "Your walking route isn't marked yet." in jane.get("/setup/done").text

    home.add_picture("jane", 1000)
    save(jane)
    assert 'href="/alerts">Continue' in jane.get("/setup").text
    alerts = jane.get("/alerts").text
    assert "Step 3 of 3" in alerts and 'href="/setup/done"' in alerts

    home.store.put_alerts(AlertSettings("jane", "token", email="j@example.com", enabled=True))
    done = jane.get("/setup/done").text
    assert "You're all set" in done and "Email alerts are on." in done
    assert SETUP_COOKIE not in jane.cookies and 'id="setup"' not in jane.get("/alerts").text


def test_going_home_leaves_setup(home):
    jane = home.link("jane")
    jane.get("/setup")
    assert 'id="setup"' not in jane.get("/history").text  # only on the pages that are steps
    jane.get("/")
    assert 'id="setup"' not in jane.get("/routes").text and 'class="tabs"' in jane.get("/routes").text


# ── Live updates and the streak ───────────────────────────────────────────


def test_changes_tells_when_something_is_new(home):
    jane, bob = home.link("jane"), home.link("bob")
    home.add_picture("jane", 1000)

    def version(browser=jane):
        return browser.get("/api/changes").json()["version"]

    empty, other = version(), version(bob)
    save(jane)
    with_route = version()
    assert with_route != empty and version() == with_route
    now = int(time.time() * 1000)
    add_finding(home, now)
    flagged = version()
    jane.post("/api/tasks", json={"finding": "1-a", "action": "handle"})
    handled = version()
    home.store.end_finding("jane", "1-a", now, "cleared")
    assert len({with_route, flagged, handled, version()}) == 4
    assert version(bob) == other
    assert home.browser().get("/api/changes").status_code == 401


def test_watching_began_when_the_first_route_was_saved(home, monkeypatch):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    home.add_picture("jane", 2000)
    assert jane.get("/api/history").json()["since_ms"] is None
    start = int(time.time())
    clock = [start]
    monkeypatch.setattr("clearpath.walking_routes.time.time", lambda: clock[0])
    save(jane)
    clock[0] += 60
    save(jane, taken_ms=2000)  # a new picture, and another clear one, don't start the count again
    jane.post("/api/clear", json={"camera": CAMERA, "taken_ms": 1000, "approved": True})
    assert home.store.list_routes("jane")[0].updated_at == start + 60
    assert jane.get("/api/history").json()["since_ms"] == start * 1000


# ── The way back ──────────────────────────────────────────────────────────


def back(page) -> str | None:
    found = re.search(r'<a class="back" id="page-back" href="([^"]*)">', page.text)
    return found and found[1]


def test_every_page_but_home_has_a_way_back(home):
    jane = home.link("jane")
    assert back(jane.get("/")) is None
    for link in pages.NAV[1:]:
        assert back(jane.get(link.href)) == "/", link.href
    for link in pages.SETTINGS:
        if link.href == "/ai":
            continue  # only there when a model is set up (test_ai_check.py)
        page = jane.get(link.href)
        assert back(page) == "/settings" and "Back to Settings" in page.text, link.href
    assert back(jane.get("/week")) == back(jane.get("/device-code")) == "/notifications"
    # A form that answers at its own address.
    assert back(jane.post("/device-code")) == "/notifications"
    assert back(jane.post("/account/delete", data={})) == "/settings"


def test_simple_view_has_the_way_back_too(home):
    jane = home.link("jane")
    jane.post("/display", data={"theme": "dark", "text": "normal", "layout": "simple"})
    assert back(jane.get("/")) is None
    assert back(jane.get("/history")) == "/" and back(jane.get("/family")) == "/settings"


def test_the_way_back_never_leads_to_a_page_someone_cannot_open(home):
    stranger = home.browser()
    assert back(stranger.get("/display")) == back(stranger.get("/install")) == "/"
    assert back(stranger.get("/alerts")) is None  # signed out


def test_in_setup_back_goes_to_the_step_before(home):
    jane = home.link("jane")
    assert back(jane.get("/setup")) == "/"
    assert back(jane.get("/routes")) == "/setup"
    assert back(jane.get("/alerts")) == "/routes"
    assert back(jane.get("/notifications")) == "/alerts"
