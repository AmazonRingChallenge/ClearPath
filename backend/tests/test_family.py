import time

import boto3
import httpx
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from clearpath import family
from clearpath.alerts import ObstructionAlerts
from clearpath.app import Deps, create_app
from clearpath.config import RingCredentials
from clearpath.emails import MemoryEmailSender
from clearpath.events import MemoryEventQueue
from clearpath.images import MemoryImageStore, image_key, reference_key
from clearpath.ring_client import RingClient
from clearpath.sessions import COOKIE as RESIDENT_COOKIE
from clearpath.sessions import sign_in
from clearpath.store import DynamoStore, Finding, MemoryStore, RouteWatch, Task, TokenRecord, WalkingRoute, WatchedThing

HALL, STAIRS = "hall-cam", "stairs-cam"
JPEG = b"\xff\xd8\xff\xe0"
SHAPE = [(0.4, 0.5), (0.6, 0.5), (0.8, 0.9), (0.2, 0.9)]


def only_logo(page: str) -> bool:
    """An email may show ClearPath's logo, but never a camera picture."""
    return page.count("<img") == 1 and '<img src="https://clearpath.example/static/logo-email.png"' in page


def now_ms() -> int:
    return int(time.time() * 1000)


@pytest.fixture(params=["memory", "dynamo"])
def store(request, monkeypatch):
    if request.param == "memory":
        yield MemoryStore()
        return
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(key, "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    with mock_aws():
        table = boto3.resource("dynamodb").create_table(
            TableName="t",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("PK", "SK", "status")],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "StatusIndex",
                    "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        yield DynamoStore("t", table)


class Home:
    def __init__(self, store, emails=None):
        self.store, self.images, self.emails = store, MemoryImageStore(), emails
        ring = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
        creds = RingCredentials("client", "secret", "key")
        self.app = create_app(
            Deps(store, MemoryEventQueue(), ring, creds, self.images, emails, "https://clearpath.example")
        )

        @self.app.get("/test/sign-in")
        def test_sign_in(account: str):
            from fastapi import Response

            response = Response()
            sign_in(store, response, account)
            return response

        self.link("margaret")

    def link(self, account):
        self.store.put_pending(TokenRecord(account, "at", "rt", int(time.time()) + 9999, 0))
        self.store.promote_pending(account)
        for camera in (HALL, STAIRS):
            self.store.put_route(WalkingRoute(account, camera, 1000, SHAPE, 1))

    def browser(self):
        return TestClient(self.app, base_url="https://testserver")

    def resident(self, account="margaret"):
        browser = self.browser()
        assert browser.get("/test/sign-in", params={"account": account}).status_code == 200
        return browser

    def invite(self, resident, name="Sam", **changes):
        body = {"name": name, "home_name": "Margaret", "cameras": [HALL], "pictures": True, **changes}
        return resident.post("/api/family", json=body)

    def join(self, token):
        browser = self.browser()
        assert browser.post("/api/join", json={"token": token}).status_code == 200
        return browser

    def helper(self, resident, name="Sam", **changes):
        """An invited person who joined: their id and their browser."""
        invited = self.invite(resident, name, **changes).json()
        return invited["member"]["id"], self.join(invited["token"])

    def find(self, camera=HALL, account="margaret", **changes) -> Finding:
        seen = now_ms() - 60_000
        finding = make_finding(self.store, account, camera, seen, **changes)
        self.images.put(image_key(account, camera, seen), JPEG + camera.encode())
        return finding


def make_finding(store, account, camera, seen, ended_ms=0) -> Finding:
    finding = Finding(account, f"{seen}-{camera}", camera, seen - 900_000, seen, seen, [0.1, 0.5, 0.2, 0.6])
    store.put_finding(finding)
    if ended_ms:
        store.end_finding(account, finding.id, ended_ms, "cleared")
    return finding


def ids(browser):
    return [f["id"] for f in browser.get("/api/shared").json()["findings"]]


def act(browser, finding, action, path="/api/shared/tasks"):
    return browser.post(path, json={"finding": finding.id, "action": action})


@pytest.fixture
def home(store):
    return Home(store)


# ── Invitations ────────────────────────────────────────────────────────────


def test_an_invitation_works_once(home):
    margaret = home.resident()
    invited = home.invite(margaret).json()
    assert invited["member"]["joined_at"] is None and invited["emailed"] is False
    token = invited["token"]
    # Only a hash is stored.
    assert token.split(".")[2] not in str([home.store.get_member("margaret", invited["member"]["id"])])

    visitor = home.browser()
    # Looking doesn't use it up, so a link preview can't.
    for _ in range(2):
        look = visitor.post("/api/join/look", json={"token": token})
        assert look.json() == {"name": "Sam", "home_name": "Margaret", "pictures": True}
    assert visitor.get("/api/shared").status_code == 401

    sam = home.join(token)
    assert sam.get("/shared").status_code == 200
    assert sam.get("/api/shared").json()["home_name"] == "Margaret"
    assert margaret.get("/api/family").json()["members"][0]["joined_at"]
    second = home.browser()
    assert second.post("/api/join", json={"token": token}).status_code == 404
    assert second.post("/api/join/look", json={"token": token}).status_code == 404


def test_the_family_cookie_is_locked_down(home):
    token = home.invite(home.resident()).json()["token"]
    cookie = home.browser().post("/api/join", json={"token": token}).headers["set-cookie"].lower()
    for flag in ("__host-clearpath-family=", "httponly", "secure", "samesite=lax", "path=/"):
        assert flag in cookie


def test_bad_tokens_are_refused(home):
    good = home.invite(home.resident()).json()["token"]
    account, member, secret = good.split(".")
    for token in ("", "x", "..", "é.a.b", f"{account}.{member}.wrong", f"{account}.other.{secret}", good + ".x"):
        assert home.browser().post("/api/join", json={"token": token}).status_code == 404, token


def test_invitations_run_out_and_can_be_renewed(home, monkeypatch):
    margaret = home.resident()
    invited = home.invite(margaret).json()
    later = time.time() + family.INVITE_SECONDS + 1
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: later)
        assert home.browser().post("/api/join", json={"token": invited["token"]}).status_code == 404

    renewed = margaret.post(f"/api/family/{invited['member']['id']}/link", json={}).json()["token"]
    assert home.browser().post("/api/join", json={"token": invited["token"]}).status_code == 404
    laptop = home.join(renewed)
    # A link for a second device keeps the first one signed in.
    again = margaret.post(f"/api/family/{invited['member']['id']}/link", json={}).json()["token"]
    phone = home.join(again)
    assert laptop.get("/api/shared").status_code == phone.get("/api/shared").status_code == 200


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"name": " "}, 422),
        ({"name": "evil.com"}, 422),
        ({"name": "Sam http://x"}, 422),
        ({"home_name": "<b>"}, 422),
        ({"name": "x" * 41}, 422),
        ({"email": "sam@example.com, bob@example.com"}, 422),
        ({"cameras": []}, 422),
        ({"cameras": ["someone-elses"]}, 422),
        ({"name": "Mary-Ann O'Neil Jr."}, 200),
        ({"name": "José"}, 200),
    ],
)
def test_what_an_invitation_accepts(changes, status):
    home = Home(MemoryStore())
    assert home.invite(home.resident(), **changes).status_code == status


def test_limits(home):
    margaret = home.resident()
    for i in range(family.MAX_MEMBERS):
        assert home.invite(margaret, email=f"p{i}@example.com").status_code == 200
    assert margaret.get("/api/family").json()["full"] is True
    assert home.invite(margaret).status_code == 409


def test_emailed_invitation(store):
    home = Home(store, MemoryEmailSender())
    margaret = home.resident()
    invited = home.invite(margaret, email="Sam@Example.com").json()
    assert invited["emailed"] is True
    [email] = home.emails.sent
    assert email.to == "sam@example.com" and email.subject == "Margaret invited you to ClearPath"
    # After the #, so the address of the page carries no secret to servers and logs.
    assert f"https://clearpath.example/join#{invited['token']}" in email.text
    assert home.invite(margaret, email="sam@example.com").status_code == 409

    path = f"/api/family/{invited['member']['id']}/link"
    assert margaret.post(path, json={}).json()["emailed"] is False
    sent = [margaret.post(path, json={"send_email": True}).json()["emailed"] for _ in range(25)]
    assert sum(sent) == family.MAX_INVITE_EMAILS_A_DAY - 1 and len(home.emails.sent) == family.MAX_INVITE_EMAILS_A_DAY


# ── Who can see what ───────────────────────────────────────────────────────


def test_family_cannot_use_anything_of_the_residents(home):
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    finding = home.find()
    home.images.put(reference_key("margaret", HALL, 1000), JPEG)
    params = {"camera": HALL, "taken_ms": finding.seen_ms}
    for path in ("/api/cameras", "/api/picture", "/api/reference", "/api/family"):
        assert sam.get(path, params=params).status_code == 401, path
    for path in ("/routes", "/family"):
        assert sam.get(path).status_code == 401, path
    assert home.invite(sam, "Mallory").status_code == 401
    assert sam.delete(f"/api/family/{sam_id}").status_code == 401
    assert sam.patch(f"/api/family/{sam_id}", json={"cameras": [STAIRS], "pictures": True}).status_code == 401
    assert sam.post(f"/api/family/{sam_id}/link", json={}).status_code == 401
    assert act(sam, finding, "resolve", "/api/tasks").status_code == 401

    # The family cookie's value isn't a resident's either, nor the other way round.
    imposter = home.browser()
    imposter.cookies.set(RESIDENT_COOKIE, sam.cookies[family.COOKIE])
    assert imposter.get("/api/cameras").status_code == 401
    imposter = home.browser()
    imposter.cookies.set(family.COOKIE, margaret.cookies[RESIDENT_COOKIE])
    assert imposter.get("/api/shared").status_code == 401
    assert margaret.get("/api/shared").status_code == 401


def test_family_sees_only_the_shared_camera(home):
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    hall, stairs = home.find(HALL), home.find(STAIRS)
    assert ids(sam) == [hall.id]
    picture = sam.get("/api/shared/picture", params={"finding": hall.id})
    assert picture.content == JPEG + HALL.encode() and picture.headers["cache-control"] == "no-store"
    assert sam.get("/api/shared/picture", params={"finding": stairs.id}).status_code == 404
    assert act(sam, stairs, "resolve").status_code == 404

    # A change applies to the very next request.
    margaret.patch(f"/api/family/{sam_id}", json={"cameras": [STAIRS], "pictures": True})
    assert ids(sam) == [stairs.id]
    assert sam.get("/api/shared/picture", params={"finding": hall.id}).status_code == 404


def test_pictures_can_be_kept_private(home):
    margaret = home.resident()
    _, sam = home.helper(margaret, pictures=False)
    finding = home.find()
    [shown] = sam.get("/api/shared").json()["findings"]
    assert shown["box"] is None
    assert sam.get("/api/shared/picture", params={"finding": finding.id}).status_code == 404
    assert act(sam, finding, "handle").status_code == 200


def test_family_loses_the_picture_when_the_spot_is_clear(home):
    _, sam = home.helper(home.resident())
    finding = home.find(ended_ms=now_ms())
    assert ids(sam) == [] and len(sam.get("/api/shared").json()["cleared"]) == 1
    assert sam.get("/api/shared/picture", params={"finding": finding.id}).status_code == 404
    assert act(sam, finding, "handle").status_code == 409


def test_another_home_is_out_of_reach(home):
    home.link("harold")
    harold, margaret = home.resident("harold"), home.resident()
    sam_id, sam = home.helper(margaret)
    theirs = home.find(account="harold")
    assert ids(sam) == []
    assert act(sam, theirs, "handle").status_code == 404
    assert harold.get("/api/family").json()["members"] == []
    harold.delete(f"/api/family/{sam_id}")
    assert harold.post(f"/api/family/{sam_id}/link", json={}).status_code == 404
    assert harold.patch(f"/api/family/{sam_id}", json={"cameras": [HALL], "pictures": True}).status_code == 404
    assert sam.get("/api/shared").status_code == 200


# ── Taking access away ─────────────────────────────────────────────────────


def test_removing_someone_works_at_once(home):
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    _, ana = home.helper(margaret, "Ana")
    finding = home.find()
    unused = margaret.post(f"/api/family/{sam_id}/link", json={}).json()["token"]
    assert margaret.delete(f"/api/family/{sam_id}").status_code == 200
    assert sam.get("/api/shared").status_code == 401 and sam.get("/shared").status_code == 401
    assert sam.get("/api/shared/picture", params={"finding": finding.id}).status_code == 401
    assert act(sam, finding, "handle").status_code == 401
    assert home.browser().post("/api/join", json={"token": unused}).status_code == 404
    # Changing someone who is gone must not add them back.
    access = {"cameras": [HALL], "pictures": True}
    assert margaret.patch(f"/api/family/{sam_id}", json=access).status_code == 404
    assert [m["name"] for m in margaret.get("/api/family").json()["members"]] == ["Ana"]
    assert ana.get("/api/shared").status_code == 200


def test_family_can_sign_out_or_leave(home):
    margaret = home.resident()
    _, sam = home.helper(margaret)
    kept = sam.cookies[family.COOKIE]
    sam.post("/shared/sign-out", follow_redirects=False)
    sam.cookies.set(family.COOKIE, kept)
    assert sam.get("/api/shared").status_code == 401
    assert len(margaret.get("/api/family").json()["members"]) == 1

    _, ana = home.helper(margaret, "Ana")
    assert ana.post("/api/shared/leave", json={}).status_code == 200
    assert [m["name"] for m in margaret.get("/api/family").json()["members"]] == ["Sam"]


def test_removing_clearpath_removes_family_too(home):
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    act(sam, home.find(), "handle")
    home.store.delete_account("margaret")
    assert sam.get("/api/shared").status_code == 401
    # Even after connecting again.
    home.link("margaret")
    assert sam.get("/api/shared").status_code == 401
    assert home.store.list_members("margaret") == [] and home.store.list_tasks("margaret") == []


def test_deleting_the_account_in_clearpath_ends_family_access(home):
    margaret = home.resident()
    _, sam = home.helper(margaret, email="sam@example.com")
    act(sam, home.find(), "handle")
    assert sam.get("/account/delete").status_code == 401
    sam.post("/account/delete", data={"confirm": "yes"}, follow_redirects=False)
    assert sam.get("/api/shared").status_code == 200
    margaret.post("/account/delete", data={"confirm": "yes"}, follow_redirects=False)
    assert sam.get("/api/shared").status_code == 401
    assert home.store.list_members("margaret") == [] and home.store.list_tasks("margaret") == []


def test_requests_other_websites_could_send_are_refused(home):
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    text = {"content": "{}", "headers": {"content-type": "text/plain"}}
    for browser, path in [
        (margaret, "/api/family"),
        (margaret, f"/api/family/{sam_id}/link"),
        (margaret, "/api/tasks"),
        (sam, "/api/shared/tasks"),
        (sam, "/api/shared/leave"),
        (sam, "/api/join"),
    ]:
        assert browser.post(path, **text).status_code == 415, path


# ── Tasks ──────────────────────────────────────────────────────────────────


def test_taking_care_of_something(home):
    margaret = home.resident()
    _, sam = home.helper(margaret)
    _, ana = home.helper(margaret, "Ana")
    finding = home.find()

    def task(browser):
        [shown] = browser.get("/api/shared").json()["findings"]
        return shown["task"]["state"], shown["task"]["by"]

    assert task(sam) == ("open", None)
    assert act(sam, finding, "handle").json()["yours"] is True
    assert task(sam) == ("handling", "You") and task(ana) == ("handling", "Sam")
    busy = act(ana, finding, "handle")
    assert busy.status_code == 409 and "Sam is already" in busy.json()["detail"]
    assert act(ana, finding, "release").status_code == 409
    assert act(sam, finding, "release").status_code == 200 and task(ana) == ("open", None)

    assert act(margaret, finding, "handle", "/api/tasks").json()["by"] == "You"
    assert task(sam) == ("handling", "Margaret")
    # Whoever moves it can say so.
    assert act(ana, finding, "resolve").status_code == 200
    assert task(sam) == ("resolved", "Ana")
    assert act(sam, finding, "resolve").status_code == 409


def test_a_removed_helper_is_no_longer_handling_it(home):
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    _, ana = home.helper(margaret, "Ana")
    finding = home.find()
    act(sam, finding, "handle")
    margaret.delete(f"/api/family/{sam_id}")
    assert ana.get("/api/shared").json()["findings"][0]["task"]["state"] == "open"
    assert act(ana, finding, "handle").status_code == 200


def test_a_later_picture_overrules_resolved():
    finding = make_finding(MemoryStore(), "margaret", HALL, 1000)
    said = Task("margaret", finding.id, "resolved", "sam", 2000, 0)
    assert family.task_view(finding, said, {"sam"}).state == "resolved"
    finding.seen_ms = 3000
    view = family.task_view(finding, said, {"sam"})
    assert view.state == "open" and view.seen_again


def test_two_people_at_once(store):
    task = Task("margaret", "f", "handling", "sam", 1, 2**33, version=1)
    assert store.put_task(task, expected_version=0)
    assert not store.put_task(Task("margaret", "f", "handling", "ana", 1, 2**33, version=1), expected_version=0)
    assert store.get_task("margaret", "f").by == "sam"


# ── Email alerts ───────────────────────────────────────────────────────────


def link_in(email, label):
    return next(line for line in email.text.splitlines() if f"/shared/alerts/{label}?" in line).split()[-1]


def seen_now(camera=HALL, flagged_ms=1_000_000, last_ms=2_000_000) -> RouteWatch:
    thing = WatchedThing("m", 100_000, last_ms, last_ms, (0, 0), [0.1, 0.5, 0.2, 0.6], 3, 0, flagged_ms)
    return RouteWatch("margaret", camera, "v", last_ms, last_ms, things=[thing])


class Clock:
    now = 2_000_000_000.0


@pytest.fixture
def mail(store):
    home = Home(store, MemoryEmailSender())
    clock = Clock()
    alerts = ObstructionAlerts(store, home.emails, "https://clearpath.example", lambda: clock.now)
    return home, alerts, clock


def turn_on(home, browser, email="sam@example.com", days=1):
    assert browser.put("/api/shared/alerts", json={"every_days": days, "email": email}).status_code == 200
    link = link_in(home.emails.sent[-1], "confirm")
    assert "Turn on" in home.browser().get(link).text  # looking changes nothing
    assert browser.get("/api/shared").json()["alerts"]["confirmed"] is False
    assert home.browser().post(link).status_code == 200
    home.emails.sent.clear()


def test_family_alerts_need_a_choice_and_a_confirmed_address(mail):
    home, alerts, _ = mail
    _, sam = home.helper(home.resident(), email="sam@example.com")
    home.emails.sent.clear()
    alerts.after_check(seen_now())
    assert home.emails.sent == []
    sam.put("/api/shared/alerts", json={"every_days": 1, "email": "sam@example.com"})
    home.emails.sent.clear()
    alerts.after_check(seen_now())
    assert home.emails.sent == []

    turn_on(home, sam)
    alerts.after_check(seen_now())
    [email] = home.emails.sent
    assert email.to == "sam@example.com" and "Margaret's home" in email.subject
    assert "https://clearpath.example/shared" in email.text and "/api/" not in email.html and only_logo(email.html)


def test_each_person_has_their_own_limit(mail):
    home, alerts, clock = mail
    margaret = home.resident()
    _, sam = home.helper(margaret)
    _, ana = home.helper(margaret, "Ana")
    turn_on(home, sam)
    turn_on(home, ana, "ana@example.com", 7)

    def told(watch):
        home.emails.sent.clear()
        alerts.after_check(watch)
        return sorted(e.to for e in home.emails.sent)

    assert told(seen_now()) == ["ana@example.com", "sam@example.com"]
    clock.now += 2 * 86_400
    assert told(seen_now()) == []  # the same thing
    assert told(seen_now(flagged_ms=1_500_000)) == ["sam@example.com"]
    assert told(seen_now(flagged_ms=1_600_000)) == []  # too soon
    clock.now += 6 * 86_400
    assert told(seen_now(flagged_ms=1_600_000)) == ["ana@example.com", "sam@example.com"]


def test_family_alerts_follow_what_the_resident_shares(mail):
    home, alerts, _ = mail
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    turn_on(home, sam)
    alerts.after_check(seen_now(STAIRS))
    margaret.delete(f"/api/family/{sam_id}")
    alerts.after_check(seen_now())
    assert home.emails.sent == []


def test_stopping_family_alerts_from_an_email(mail):
    home, alerts, clock = mail
    _, sam = home.helper(home.resident())
    turn_on(home, sam)
    alerts.after_check(seen_now())
    [email] = home.emails.sent
    assert email.unsubscribe_url == link_in(email, "stop")
    stranger = home.browser()
    assert stranger.get(email.unsubscribe_url).status_code == 200
    assert sam.get("/api/shared").json()["alerts"]["every_days"] == 1
    # What a mail app sends for its own Unsubscribe button.
    assert stranger.post(email.unsubscribe_url, data={"List-Unsubscribe": "One-Click"}).status_code == 200
    clock.now += 2 * 86_400
    alerts.after_check(seen_now(flagged_ms=1_500_000))
    assert len(home.emails.sent) == 1
    # The link does nothing else.
    assert stranger.get("/api/shared").status_code == 401
    assert stranger.get(email.unsubscribe_url[:-1] + "!").status_code == 404


def test_a_new_address_must_be_confirmed_again(mail):
    home, alerts, _ = mail
    _, sam = home.helper(home.resident())
    sam.put("/api/shared/alerts", json={"every_days": 1, "email": "typo@example.com"})
    old = link_in(home.emails.sent[-1], "confirm")
    turn_on(home, sam)
    assert home.browser().post(old).status_code == 404
    sam.put("/api/shared/alerts", json={"every_days": 1, "email": "new@example.com"})
    home.emails.sent.clear()
    alerts.after_check(seen_now())
    assert home.emails.sent == []


def test_a_refused_family_alert_is_tried_again(mail):
    home, alerts, _ = mail
    _, sam = home.helper(home.resident())
    turn_on(home, sam)
    send, home.emails.send = home.emails.send, lambda email: False
    alerts.after_check(seen_now())
    home.emails.send = send
    alerts.after_check(seen_now())
    assert len(home.emails.sent) == 1


def test_no_alert_choice_without_email():
    home = Home(MemoryStore())
    _, sam = home.helper(home.resident())
    assert sam.get("/api/shared").json()["alerts"] is None
    assert sam.put("/api/shared/alerts", json={"every_days": 1, "email": "s@example.com"}).status_code == 503
