import json
import re
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import boto3
import httpx
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from helpers import press, remove

from clearpath import alerts
from clearpath.alerts import DAY_SECONDS, ObstructionAlerts
from clearpath.app import Deps, create_app
from clearpath.config import RingCredentials
from clearpath.emails import MemoryEmailSender
from clearpath.events import MemoryEventQueue
from clearpath.images import MemoryImageStore
from clearpath.locks import Busy
from clearpath.ring_client import RingClient
from clearpath.sessions import sign_in
from clearpath.store import AlertSettings, DynamoStore, MemoryStore, RouteWatch, TokenRecord, WatchedThing

BASE = "https://testserver"
MINUTE = 60_000
START = 1_800_000_000_000


def only_logo(page: str) -> bool:
    """An email may show ClearPath's logo, but never a camera picture."""
    return page.count("<img") == 1 and f'<img src="{BASE}/static/logo-email.png"' in page


class Refusing(MemoryEmailSender):
    refuse = False

    def send(self, email):
        return False if self.refuse else super().send(email)


class Home:
    def __init__(self, store=None, emails=True):
        self.store = store or MemoryStore()
        self.emails = Refusing() if emails else None
        ring = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))))
        creds = RingCredentials("c", "s", "k")
        self.app = create_app(
            Deps(self.store, MemoryEventQueue(), ring, creds, MemoryImageStore(), self.emails, BASE)
        )

        @self.app.get("/test/sign-in/{account}")
        def test_sign_in(account: str):
            from fastapi import Response

            response = Response()
            sign_in(self.store, response, account)
            return response

    def browser(self, account=None) -> TestClient:
        browser = TestClient(self.app, base_url=BASE)
        if account:
            self.store.put_pending(TokenRecord(account, "at", "rt", int(time.time()) + 9999, 0, "j***e@example.com"))
            self.store.promote_pending(account)
            browser.get(f"/test/sign-in/{account}")
        return browser

    def code(self) -> str:
        return re.match(r"\d{6}", self.emails.sent[-1].subject)[0]

    def later(self, account="jane", seconds=60):
        """Pretend the emails so far were sent a while ago."""
        s = self.store.get_alerts(account)
        assert self.store.put_alerts(replace(s, mails_at=[t - seconds for t in s.mails_at]))

    def confirmed(self, account="jane", address="jane@example.com") -> TestClient:
        browser = self.browser(account)
        browser.post("/alerts/address", data={"email": address})
        res = browser.post("/alerts/code", data={"code": self.code()})
        assert "alerts are on" in res.text
        self.later(account)
        return browser


@pytest.fixture
def home():
    return Home()


def link_in(email, path):
    url = next(u for u in re.findall(r"https://\S+", email.text) if urlsplit(u).path == path)
    return url, parse_qs(urlsplit(url).query)["a"][0]


# ── Settings ───────────────────────────────────────────────────────────────


def test_an_address_gets_alerts_only_after_its_code_is_typed_in(home):
    browser = home.browser("jane")
    assert "Send me a code" in browser.get("/alerts").text
    res = browser.post("/alerts/address", data={"email": " Jane@Example.com "})
    assert "We sent a code to" in res.text
    assert home.emails.sent[0].to == "jane@example.com"
    assert home.store.get_alerts("jane").email is None
    res = browser.post("/alerts/code", data={"code": "000000" if home.code() != "000000" else "111111"})
    assert res.status_code == 422 and "isn&#x27;t right" in res.text
    code = home.code()
    res = browser.post("/alerts/code", data={"code": f"{code[:3]} {code[3:]}"})  # as people type them
    assert "alerts are on" in res.text
    s = home.store.get_alerts("jane")
    assert (s.email, s.enabled, s.every_days, s.code) == ("jane@example.com", True, 1, None)


def test_a_code_stops_working_after_five_tries_or_fifteen_minutes(home):
    browser = home.browser("jane")
    browser.post("/alerts/address", data={"email": "jane@example.com"})
    wrong = "000000" if home.code() != "000000" else "111111"
    for _ in range(5):
        browser.post("/alerts/code", data={"code": wrong})
    assert "ask for a new one" in browser.post("/alerts/code", data={"code": home.code()}).text
    home.later()
    browser.post("/alerts/address", data={"email": "jane@example.com"})
    s = home.store.get_alerts("jane")
    home.store.put_alerts(replace(s, code_until=int(time.time()) - 1))
    assert browser.post("/alerts/code", data={"code": home.code()}).status_code == 422
    assert home.store.get_alerts("jane").email is None


def test_emails_from_the_page_are_limited(home):
    browser = home.browser("jane")
    statuses = []
    for _ in range(10):
        statuses.append(browser.post("/alerts/address", data={"email": "x@example.com"}).status_code)
        if statuses[-1] == 200:
            assert browser.post("/alerts/address", data={"email": "x@example.com"}).status_code == 429  # too soon
            home.later()
    assert statuses == [200] * 8 + [429] * 2 and len(home.emails.sent) == 8


def test_bad_addresses_and_refused_emails_are_explained(home):
    browser = home.browser("jane")
    assert "look like an email address" in browser.post("/alerts/address", data={"email": "a@b.com,c@d.com"}).text
    home.emails.refuse = True
    res = browser.post("/alerts/address", data={"email": "jane@example.com"})
    assert res.status_code == 502 and "couldn&#x27;t be sent" in res.text and "We sent a code" not in res.text


def test_changing_the_address_keeps_the_old_one_until_confirmed_and_stays_off(home):
    browser = home.confirmed()
    browser.post("/alerts/frequency", data={"every_days": 0})
    res = browser.post("/alerts/address", data={"email": "new@example.com"})
    assert "new@example.com" in res.text and "jane@example.com" in res.text
    assert home.store.get_alerts("jane").email == "jane@example.com"
    browser.post("/alerts/code", data={"code": home.code()})
    s = home.store.get_alerts("jane")
    assert (s.email, s.enabled) == ("new@example.com", False)


def test_frequency_test_email_and_removal(home):
    browser = home.confirmed()
    assert 'value="7" checked' in browser.post("/alerts/frequency", data={"every_days": 7}).text
    assert browser.post("/alerts/frequency", data={"every_days": 0.5}).status_code == 422
    assert browser.post("/alerts/frequency", data={"every_days": 3}).status_code == 422
    assert "test email is on its way" in browser.post("/alerts/test").text
    test_email = home.emails.sent[-1]
    assert "alerts are off" in browser.post("/alerts/remove").text
    assert "jane@example.com" not in json.dumps(home.store.get_alerts("jane").__dict__)
    url, _ = link_in(test_email, "/alerts/open")
    assert home.browser().get(url).status_code == 404


def test_signed_out_people_see_and_change_nothing(home):
    home.confirmed()
    stranger = home.browser()
    assert stranger.get("/alerts").status_code == 401
    for path in ("address", "code", "frequency", "test", "remove"):
        assert stranger.post(f"/alerts/{path}", data={"every_days": 0, "email": "x@example.com", "code": "1"}).status_code == 401
    s = home.store.get_alerts("jane")
    assert s.enabled and s.email == "jane@example.com"


def test_without_email_set_up_the_page_says_so():
    home = Home(emails=False)
    browser = home.browser("jane")
    assert "isn't set up" in browser.get("/alerts").text
    assert browser.post("/alerts/address", data={"email": "jane@example.com"}).status_code == 503


# ── Links in emails ────────────────────────────────────────────────────────


def test_the_link_asks_for_a_code_sent_to_the_confirmed_address(home):
    browser = home.confirmed()
    browser.post("/alerts/test")
    home.later()
    url, a = link_in(home.emails.sent[-1], "/alerts/open")
    assert browser.get(url, follow_redirects=False).headers["location"] == "/"

    phone = home.browser()
    count = len(home.emails.sent)
    page = phone.get(url)
    assert "j***e@example.com" in page.text and "jane@example.com" not in page.text
    assert len(home.emails.sent) == count  # a mail filter opening the link sends nothing
    assert phone.get("/alerts").status_code == 401
    assert "Check your email" in press(phone, "/alerts/open", {"a": a}).text
    assert home.emails.sent[-1].to == "jane@example.com"
    code = home.code()
    # A sign-in code can't confirm an address.
    assert browser.post("/alerts/code", data={"code": code}).status_code == 422
    res = press(phone, "/alerts/open", {"a": a, "code": code}, follow_redirects=False)
    assert res.headers["location"] == "/"
    assert phone.get("/alerts").status_code == 200
    assert "expired" in press(home.browser(), "/alerts/open", {"a": a, "code": code}).text  # used


def test_someone_elses_link_does_not_open_my_page(home):
    home.confirmed().post("/alerts/test")
    url, _ = link_in(home.emails.sent[-1], "/alerts/open")
    assert "Email me a code" in home.browser("bob").get(url).text


@pytest.mark.parametrize("a", ["", "x", "amFuZQ.wrong", "amFuZQ.", "é.é"])
def test_made_up_links_do_nothing(home, a):
    home.confirmed()
    for method in ("get", "post"):
        assert getattr(home.browser(), method)("/alerts/unsubscribe", params={"a": a}).status_code == 404
    assert press(home.browser(), "/alerts/open", {"a": a}).status_code == 404
    assert home.store.get_alerts("jane").enabled


def test_unsubscribing_from_the_email_or_the_mail_apps_button(home):
    home.confirmed().post("/alerts/test")
    url, _ = link_in(home.emails.sent[-1], "/alerts/unsubscribe")
    anyone = home.browser()
    assert "How often" in anyone.get(url).text
    assert home.store.get_alerts("jane").enabled  # opening the page changes nothing
    assert "At most one email a week" in anyone.post(url, data={"every_days": 7}).text
    assert home.store.get_alerts("jane").every_days == 7
    anyone.post(url, data={"List-Unsubscribe": "One-Click"})
    assert not home.store.get_alerts("jane").enabled


def test_removing_clearpath_removes_the_address(home):
    browser = home.confirmed()
    remove(home.store, "jane")
    assert home.store.get_alerts("jane") is None
    assert browser.get("/alerts").status_code == 401


# ── Sending alerts ─────────────────────────────────────────────────────────


def thing(flagged, seen, first=START):
    return WatchedThing("", first, seen, seen, (0, 0), [0.1, 0.1, 0.2, 0.2], 3, 0, flagged)


def watch(*things, last, camera="cam-1"):
    return RouteWatch("jane", camera, "v", last_ms=last, checked_ms=last, things=list(things))


class Alerts:
    def __init__(self, **settings):
        self.store, self.emails, self.time = MemoryStore(), Refusing(), START // 1000
        defaults = {"email": "jane@example.com", "enabled": True}
        self.store.put_alerts(AlertSettings("jane", "tok", **{**defaults, **settings}))
        self.alerts = ObstructionAlerts(self.store, self.emails, BASE, now=lambda: self.time)

    def check(self, *things, last, **kw):
        return self.alerts.after_check(watch(*things, last=last, **kw))


def test_one_email_per_thing_without_a_picture():
    a, t = Alerts(), START + 15 * MINUTE
    assert not a.check(thing(0, t), last=t)  # still only being watched
    assert a.check(thing(t, t), last=t)
    [email] = a.emails.sent
    assert email.subject == "Possible obstruction on your walking route"
    assert "about 15 minutes" in email.text and only_logo(email.html)
    assert email.unsubscribe_url == link_in(email, "/alerts/unsubscribe")[0]
    a.time += 3 * DAY_SECONDS
    assert not a.check(thing(t, t + MINUTE), last=t + MINUTE)  # already told


def test_a_second_thing_waits_a_day_and_is_sent_only_if_still_there():
    a, t = Alerts(), START + 15 * MINUTE
    a.check(thing(t, t), last=t)
    t2 = t + 60 * MINUTE
    a.time += 3600
    assert not a.check(thing(t, t2), thing(t2, t2), last=t2)
    a.time += DAY_SECONDS
    t3 = t2 + 24 * 60 * MINUTE
    assert not a.check(thing(t2, t2), last=t3)  # someone is in front of it, or it wasn't seen
    assert a.check(thing(t2, t3), last=t3)
    assert not a.check(thing(t2, t3), last=t3)


def test_weekly_off_and_unconfirmed():
    t = START + 15 * MINUTE
    a = Alerts(every_days=7, last_sent_at=START // 1000 - 6 * DAY_SECONDS)
    assert not a.check(thing(t, t), last=t)
    a.time += DAY_SECONDS
    assert a.check(thing(t, t), last=t)
    assert not Alerts(enabled=False).check(thing(t, t), last=t)
    assert not Alerts(email=None).check(thing(t, t), last=t)


def test_the_limit_covers_all_cameras():
    a, t = Alerts(), START + 15 * MINUTE
    assert a.check(thing(t, t), last=t)
    assert not a.check(thing(t, t), last=t, camera="cam-2")
    a.time += DAY_SECONDS
    assert a.check(thing(t, t), last=t, camera="cam-2")


def test_a_refused_alert_is_tried_again_with_the_next_picture():
    a, t = Alerts(), START + 15 * MINUTE
    a.emails.refuse = True
    assert not a.check(thing(t, t), last=t)
    a.emails.refuse = False
    assert a.check(thing(t, t + MINUTE), last=t + MINUTE)


def test_two_pictures_at_once_send_one_email(monkeypatch):
    a, t = Alerts(), START + 15 * MINUTE
    monkeypatch.setattr(alerts, "SEND_WAIT_SECONDS", 0)
    send = a.emails.send

    def racing(email):
        with pytest.raises(Busy):  # another worker, while this one is still sending
            a.check(thing(t, t), last=t)
        return send(email)

    a.emails.send = racing
    a.check(thing(t, t), last=t)
    a.check(thing(t, t), last=t)
    assert len(a.emails.sent) == 1


@mock_aws
def test_dynamo_keeps_settings_and_never_brings_back_a_deleted_account():
    db = boto3.resource("dynamodb", region_name="us-east-2")
    table = db.create_table(
        TableName="t",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")],
        BillingMode="PAY_PER_REQUEST",
    )
    store = DynamoStore("t", table)
    assert store.get_alerts("jane") is None
    first = AlertSettings("jane", "tok", "jane@example.com", True, alerted={"cam-1": START}, mails_at=[1, 2])
    assert store.put_alerts(first) and not store.put_alerts(first)
    saved = store.get_alerts("jane")
    assert saved == replace(first, version=1)
    remove(store, "jane")
    assert store.get_alerts("jane") is None
    assert not store.put_alerts(saved)


def test_a_box_left_on_the_route_sends_one_email():
    from test_obstructions import ACCOUNT, BOX, CAMERA, CLEAR, ROUTE, picture

    from clearpath.capture import ImageCapture
    from clearpath.images import image_key
    from clearpath.obstructions import ObstructionFinder
    from clearpath.ring_client import Image
    from clearpath.store import WalkingRoute

    a, images = Alerts(), MemoryImageStore()
    a.store.linked[ACCOUNT] = TokenRecord(ACCOUNT, "at", "rt", 2**40, 0)
    images.put_reference(ACCOUNT, CAMERA, START, CLEAR)
    a.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, ROUTE, 0))
    capture = ImageCapture(a.store, None, images, finder=ObstructionFinder(a.store, images), alerts=a.alerts)
    for minute, content in [(1, picture(BOX)), (6, picture(BOX, light=0.95)), (12, picture(BOX)), (15, picture(BOX))]:
        taken = START + minute * MINUTE
        capture._fetch = lambda *_: Image(content, "image/jpeg", taken, "motion")
        assert capture.after_motion(ACCOUNT, CAMERA, taken) == image_key(ACCOUNT, CAMERA, taken)
    assert [e.subject for e in a.emails.sent] == ["Possible obstruction on your walking route"]
