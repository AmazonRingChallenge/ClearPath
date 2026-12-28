"""Stored findings, and the pages around them."""

import time

import boto3
import pytest
from moto import mock_aws
from helpers import remove
from test_obstructions import ACCOUNT, BOX, CAMERA, FAR_BOX, MINUTE, START, picture
from test_obstructions import Home as Watched
from test_walking_routes import Home as Linked
from test_walking_routes import save

from clearpath import pages
from clearpath.store import FINDING_DAYS, DynamoStore, Finding, MemoryStore

DAY_MS = 24 * 60 * MINUTE


@pytest.fixture
def home(monkeypatch):
    # The pictures are from START, so the history has to be read around then.
    monkeypatch.setattr("clearpath.store.time.time", lambda: START / 1000)
    return Watched()


def found(home):
    return home.store.list_findings(ACCOUNT)


def test_a_finding_is_kept_from_flagged_to_gone(home):
    home.see(1, picture(BOX))
    home.see(8, picture(BOX))
    assert found(home) == []
    home.see(15, picture(BOX))
    [first] = found(home)
    assert (first.first_ms, first.flagged_ms, first.ended_ms) == (START + MINUTE, START + 15 * MINUTE, 0)
    home.see(30, picture(BOX))
    [again] = found(home)
    assert again.id == first.id and again.seen_ms == START + 30 * MINUTE
    home.see(40, picture())
    [ended] = found(home)
    assert (ended.id, ended.ended, ended.ended_ms) == (first.id, "cleared", START + 40 * MINUTE)


def test_two_things_flagged_by_one_picture_are_two_findings(home):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX, FAR_BOX))
    assert len({f.id for f in found(home)}) == 2
    home.see(20, picture(FAR_BOX))
    assert sorted(bool(f.ended_ms) for f in found(home)) == [False, True]


def test_the_next_picture_repairs_a_missed_ending(home, monkeypatch):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    with monkeypatch.context() as broken:
        broken.setattr(home.finder, "_keep_history", lambda watch: None)
        home.see(20, picture())
    assert not found(home)[0].ended_ms
    home.see(25, picture())
    assert found(home)[0].ended == "cleared"


@pytest.mark.parametrize("kind", ["memory", "dynamo"])
def test_store(kind, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        store = MemoryStore()
        if kind == "dynamo":
            keys = [("PK", "HASH"), ("SK", "RANGE")]
            table = boto3.resource("dynamodb").create_table(
                TableName="t",
                KeySchema=[{"AttributeName": n, "KeyType": k} for n, k in keys],
                AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n, _ in keys],
                BillingMode="PAY_PER_REQUEST",
            )
            store = DynamoStore("t", table)
        now = int(time.time() * 1000)

        def finding(id="2-b", seen_ms=now, account="jane"):
            return Finding(account, id, CAMERA, now - 9, now - 5, seen_ms, [0.1, 0.2, 0.3, 0.4])

        store.put_finding(finding())
        store.put_finding(finding(seen_ms=now - 3))  # an older picture, handled late
        store.put_finding(finding("3-c", seen_ms=now - (FINDING_DAYS + 1) * DAY_MS))
        store.put_finding(finding("1-a"))
        store.put_finding(finding(account="bob"))
        assert store.list_findings("jane") == [finding(), finding("1-a")]  # newest first, without the expired one
        assert store.get_finding("jane", "2-b") == finding()
        assert store.get_finding("jane", "3-c") is None and store.get_finding("jane", "nope") is None

        assert store.end_finding("jane", "2-b", now + 1, "cleared")
        assert not store.end_finding("jane", "2-b", now + 2, "dismissed")
        assert not store.end_finding("jane", "nope", now, "cleared")
        store.put_finding(finding(seen_ms=now + 5))  # never reopened
        assert (store.get_finding("jane", "2-b").ended, store.get_finding("jane", "2-b").ended_ms) == ("cleared", now + 1)

        remove(store, "jane")
        assert store.list_findings("jane") == [] and len(store.list_findings("bob")) == 1


# ── Pages ─────────────────────────────────────────────────────────────────


def add_finding(home, taken_ms, id="1-a", account="jane"):
    now = int(time.time() * 1000)
    home.store.put_finding(Finding(account, id, "cam-1", now, now, taken_ms, [0.1, 0.2, 0.3, 0.4]))


def test_a_wrongly_approved_picture_can_be_taken_back():
    home = Linked()
    jane = home.link("jane")
    now = int(time.time() * 1000)
    for taken_ms in (1000, now, now + 1):
        home.add_picture("jane", taken_ms)
    save(jane)
    add_finding(home, now)
    add_finding(home, now + 1, "2-b")
    body = {"camera": "cam-1", "taken_ms": now, "approved": True}
    assert jane.post("/api/clear", json=body).json()["also_clear"] == [now]
    assert {f.id: f.ended for f in home.store.list_findings("jane")} == {"1-a": "dismissed", "2-b": "restarted"}

    version = home.store.list_routes("jane")[0].version
    assert jane.post("/api/clear/remove", json=body).json()["also_clear"] == []
    assert home.store.list_routes("jane")[0].version != version  # watching starts again
    assert home.images.get_reference("jane", "cam-1", now) is None
    assert home.images.get_reference("jane", "cam-1", 1000)
    assert jane.post("/api/clear/remove", json=body).status_code == 404
    # The picture the route is drawn on can't be removed this way.
    assert jane.post("/api/clear/remove", json={**body, "taken_ms": 1000}).status_code == 404


def test_history_belongs_to_the_signed_in_account():
    home = Linked()
    jane, bob = home.link("jane"), home.link("bob")
    add_finding(home, int(time.time() * 1000))
    [entry] = jane.get("/api/history").json()["findings"]
    assert entry["id"] == "1-a" and entry["ended_ms"] is None
    bobs = bob.get("/api/history").json()
    assert bobs["since_ms"] is None and bobs["findings"] == []
    assert bobs["home"] != jane.get("/api/history").json()["home"]
    assert home.browser().get("/api/history").status_code == 401


def test_home_history_and_settings_pages(monkeypatch):
    home = Linked()
    stranger, jane = home.browser(), home.link("jane")
    assert "How it works" in stranger.get("/").text
    for path in ("/history", "/settings"):
        page = stranger.get(path)
        assert page.status_code == 401 and "Sign in through Ring" in page.text and 'class="tabs"' not in page.text
    for path in ("/", "/routes", "/history", "/settings"):
        page = jane.get(path)
        assert page.status_code == 200 and f'<a href="{path}" aria-current=page>' in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    # Settings lists a page only once the app has it.
    links = [pages.Link("x", "/nowhere", "Not built", "bell"), pages.Link("y", "/history", "Is built", "bell")]
    monkeypatch.setattr(pages, "SETTINGS", links)
    text = jane.get("/settings").text
    assert "j***e@example.com" in text and "Is built" in text and "Not built" not in text


def test_the_account_label_is_escaped():
    home = Linked()
    jane = home.link("jane")
    home.store.linked["jane"].account_identifier = "<b>x"
    assert "&lt;b&gt;x" in jane.get("/settings").text
