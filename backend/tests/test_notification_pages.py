import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from test_family import store  # noqa: F401  (the same tests on both stores)

from helpers import press, remove

from clearpath import family
from clearpath.app import Deps, create_app
from clearpath.config import RingCredentials
from clearpath.emails import MemoryEmailSender
from clearpath.events import MemoryEventQueue
from clearpath.family import pack
from clearpath.images import MemoryImageStore
from clearpath.push import MemoryPushSender, Result
from clearpath.ring_client import RingClient
from clearpath.sessions import sign_in
from clearpath.store import RESIDENT_ID, AlertSettings, Member, TokenRecord

BASE = "https://clearpath.example"
KEYS = {
    "p256dh": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
    "auth": "BTBZMqHH6r4Tts7J_aSIgg",
}
PHONE = {"endpoint": "https://web.push.apple.com/phone", "zone": "America/Chicago", **KEYS}
CHOICES = {"alerts": True, "bedtime": True, "bedtime_at": 1290, "weekly": True, "zone": "Europe/London"}


class Home:
    def __init__(self, store):  # noqa: F811
        self.store, self.push = store, MemoryPushSender()
        ring = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
        self.app = create_app(
            Deps(store, MemoryEventQueue(), ring, RingCredentials("c", "s", "k"), MemoryImageStore(), MemoryEmailSender(), BASE, self.push)
        )

        @self.app.get("/test/sign-in")
        def test_sign_in(account: str):
            from fastapi import Response

            response = Response()
            sign_in(store, response, account)
            return response

    def resident(self, account="jane"):
        if self.store.get_linked(account) is None:
            self.store.put_pending(TokenRecord(account, "a", "r", int(time.time()) + 999, 0))
            self.store.promote_pending(account)
        browser = TestClient(self.app, base_url=BASE)
        browser.get("/test/sign-in", params={"account": account})
        return browser

    def helper(self, name="Ann", account="jane", browser=None, cameras=("hall",)):
        member, token = family.new_member(account, name, account.title(), list(cameras), False, None)
        self.store.add_member(member)
        browser = browser or TestClient(self.app, base_url=BASE)
        assert browser.post("/api/join", json={"token": token}).status_code == 200
        return browser, member.member_id


@pytest.fixture
def home(store):  # noqa: F811
    return Home(store)


def test_turning_a_phone_on_testing_it_and_turning_it_off(home):
    jane = home.resident()
    assert "Phone and reminders" in jane.get("/settings").text
    assert jane.get("/notifications").status_code == 200
    assert jane.get("/api/notifications").json()["devices"] == []
    on = jane.put("/api/notifications/device", json=PHONE).json()
    assert len(on["devices"]) == 1 and on["alerts"] is True and on["bedtime"] is False
    assert home.store.get_notify("jane", RESIDENT_ID).zone == "America/Chicago"
    assert jane.post("/api/notifications/test", json={"endpoint": PHONE["endpoint"]}).status_code == 200
    assert home.push.sent[0][1].url == "/notifications"
    assert jane.post("/api/notifications/test", json={"endpoint": PHONE["endpoint"]}).status_code == 429
    off = jane.request("DELETE", "/api/notifications/device", json={"endpoint": PHONE["endpoint"]}).json()
    assert off["devices"] == []
    assert jane.post("/api/notifications/test", json={"endpoint": PHONE["endpoint"]}).status_code == 409


def test_choices_are_kept_when_a_second_device_is_added(home):
    jane = home.resident()
    jane.put("/api/notifications/device", json=PHONE)
    saved = jane.put("/api/notifications", json={**CHOICES, "alerts": False}).json()
    assert (saved["alerts"], saved["bedtime"], saved["bedtime_at"], saved["weekly"]) == (False, True, 1290, True)
    again = jane.put("/api/notifications/device", json={**PHONE, "endpoint": "https://web.push.apple.com/two"}).json()
    assert again["alerts"] is False and len(again["devices"]) == 2


def test_the_camera_moved_message_is_on_until_turned_off(home):
    jane = home.resident()
    assert jane.get("/api/notifications").json()["moved"] is True
    assert jane.put("/api/notifications", json={**CHOICES, "moved": False}).json()["moved"] is False
    assert jane.put("/api/notifications", json=CHOICES).json()["moved"] is False  # a page from before this existed


def test_nights_are_off_until_chosen(home):
    jane = home.resident()
    assert jane.get("/api/notifications").json()["nights"] is False
    assert jane.put("/api/notifications", json={**CHOICES, "nights": True}).json()["nights"] is True
    assert jane.put("/api/notifications", json=CHOICES).json()["nights"] is True  # a page from before this existed


def test_strange_input_is_refused(home):
    jane = home.resident()
    bad = [{"endpoint": "https://169.254.169.254/"}, {"p256dh": "AAAA"}, {"auth": "x"}]
    assert [jane.put("/api/notifications/device", json={**PHONE, **b}).status_code for b in bad] == [422] * 3
    assert jane.put("/api/notifications", json={**CHOICES, "bedtime_at": 1291}).status_code == 422
    assert jane.put("/api/notifications", json={**CHOICES, "zone": "../../etc/passwd"}).status_code == 200
    assert home.store.get_notify("jane", RESIDENT_ID).zone == "America/New_York"
    assert jane.put("/api/notifications/turns", json={"hours": 3, "order": []}).status_code == 422
    assert jane.put("/api/notifications", content="{}", headers={"content-type": "text/plain"}).status_code == 415


def test_only_ten_devices_are_kept(home):
    jane = home.resident()
    for i in range(12):
        state = jane.put("/api/notifications/device", json={**PHONE, "endpoint": f"https://web.push.apple.com/{i}"}).json()
    assert len(state["devices"]) == 10


def test_a_test_that_fails_says_so(home):
    jane = home.resident()
    jane.put("/api/notifications/device", json=PHONE)
    home.push.answer = Result.GONE
    assert jane.post("/api/notifications/test", json={"endpoint": PHONE["endpoint"]}).status_code == 502
    assert home.store.list_devices("jane", RESIDENT_ID) == []


def test_signed_out_people_get_nothing(home):
    home.resident()
    nobody = TestClient(home.app, base_url=BASE)
    for prefix in ("", "/shared"):
        assert nobody.get(f"{prefix}/notifications").status_code == 401
        assert nobody.get(f"{prefix}/week").status_code == 401
        assert nobody.get(f"/api{prefix}/notifications").status_code == 401
        assert nobody.put(f"/api{prefix}/notifications/device", json=PHONE).status_code == 401
        assert nobody.post(f"{prefix}/device-code").status_code == 401


def test_residents_and_family_have_separate_settings(home):
    jane = home.resident()
    ann, ann_id = home.helper()
    ann.put("/api/shared/notifications/device", json=PHONE)
    assert jane.get("/api/notifications").json()["devices"] == []
    assert ann.get("/api/notifications").status_code == 401
    assert ann.put("/api/notifications/turns", json={"hours": 2, "order": []}).status_code == 401
    assert ann.get("/api/shared/notifications").json()["turns"] is None
    assert len(home.store.list_devices("jane", ann_id)) == 1


def test_signing_out_stops_notifications_on_that_device(home):
    jane, tablet = home.resident(), home.resident()
    jane.put("/api/notifications/device", json=PHONE)
    tablet.put("/api/notifications/device", json={**PHONE, "endpoint": "https://web.push.apple.com/tablet"})
    jane.post("/sign-out")
    assert [d.endpoint for d in home.store.list_devices("jane", RESIDENT_ID)] == ["https://web.push.apple.com/tablet"]
    ann, ann_id = home.helper()
    ann.put("/api/shared/notifications/device", json=PHONE)
    ann.post("/shared/sign-out")
    assert home.store.list_devices("jane", ann_id) == []


def test_removing_someone_or_the_account_forgets_everything(home):
    jane = home.resident()
    ann, ann_id = home.helper()
    ann.put("/api/shared/notifications/device", json=PHONE)
    jane.delete(f"/api/family/{ann_id}")
    assert home.store.get_notify("jane", ann_id) is None and home.store.list_devices("jane", ann_id) == []
    jane.put("/api/notifications/device", json=PHONE)
    code = make_code(jane)
    remove(home.store, "jane")
    assert home.store.get_notify("jane", RESIDENT_ID) is None and home.store.list_devices("jane", RESIDENT_ID) == []
    home.resident()  # connected again
    assert press(TestClient(home.app, base_url=BASE), "/code", {"code": code}).status_code == 422


def test_the_resident_sets_the_order(home):
    jane = home.resident()
    (_, ann), (_, bob) = home.helper("Ann"), home.helper("Bob")
    state = jane.put("/api/notifications/turns", json={"hours": 4, "order": [bob, ann, bob, "stranger"]}).json()
    assert state["turns"]["hours"] == 4
    assert [p["name"] for p in state["turns"]["people"]] == ["Bob", "Ann"]
    assert home.store.get_notify("jane", RESIDENT_ID).turn_order == [bob, ann]


def test_a_helper_in_two_homes_chooses_for_each(home):
    home.resident("jane"), home.resident("rose")
    ann, at_jane = home.helper()
    ann, at_rose = home.helper(account="rose", browser=ann)
    assert ann.get("/shared/notifications", follow_redirects=False).headers["location"] == "/shared"
    assert ann.get(f"/shared/notifications?home={at_rose}").status_code == 200
    assert ann.put(f"/api/shared/notifications/device?home={at_rose}", json=PHONE).status_code == 200
    assert home.store.list_devices("jane", at_jane) == [] and len(home.store.list_devices("rose", at_rose)) == 1
    assert "Rose" in ann.get(f"/shared/week?home={at_rose}").text


# ── A code for another device ──────────────────────────────────────────────


def make_code(browser, path="/device-code"):
    return re.search(r'class="code">([A-Z0-9-]+)<', browser.post(path).text)[1]


def test_a_code_signs_another_device_in_once(home):
    jane = home.resident()
    assert 'class="code"' not in jane.get("/device-code").text
    code = make_code(jane)
    phone, other = (TestClient(home.app, base_url=BASE) for _ in range(2))
    assert "Type a code" in phone.get("/notifications").text
    assert press(phone, "/code", {"code": f" {code.lower()} "}, follow_redirects=False).headers["location"] == "/"
    assert phone.get("/api/notifications").status_code == 200
    assert press(other, "/code", {"code": code}).status_code == 422


def test_an_old_code_and_one_from_another_website_do_nothing(home, monkeypatch):
    jane = home.resident()
    code = make_code(jane)
    phone = TestClient(home.app, base_url=BASE)
    assert press(phone, "/code", {"code": code}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 601)
    assert press(phone, "/code", {"code": code}).status_code == 422


def test_a_helpers_code_covers_all_their_homes_but_not_ones_they_left(home):
    home.resident("jane"), home.resident("rose")
    ann, at_jane = home.helper()
    ann, _ = home.helper(account="rose", browser=ann)
    phone = TestClient(home.app, base_url=BASE)
    code = make_code(ann, "/shared/device-code")
    assert press(phone, "/code", {"code": code}).status_code == 200
    assert len(phone.get("/api/shared").json()["homes"]) == 2
    tablet = TestClient(home.app, base_url=BASE)
    code = make_code(ann, "/shared/device-code")
    home.store.remove_member("jane", at_jane)
    press(tablet, "/code", {"code": code})
    assert [h["home_name"] for h in tablet.get("/api/shared").json()["homes"]] == ["Rose"]


# ── The weekly email's link, and the script for notifications ──────────────


def test_the_weekly_email_can_be_stopped_from_its_link(home):
    jane = home.resident()
    jane.put("/api/notifications", json=CHOICES)
    home.store.put_alerts(AlertSettings("jane", "secret", email="jane@example.com"))
    home.store.add_member(Member("jane", "ann", "Ann", "Jane", ["hall"], False, 1, joined_at=1))
    nobody = TestClient(home.app, base_url=BASE)
    for wrong in ("", "x", pack("jane", RESIDENT_ID, "guess"), pack("jane", "ann", "secret"), pack("jane", "gone", "secret")):
        assert nobody.post("/weekly/stop", params={"a": wrong}).status_code == 404
    link = {"a": pack("jane", RESIDENT_ID, "secret")}
    assert nobody.get("/weekly/stop", params=link).status_code == 200
    assert home.store.get_notify("jane", RESIDENT_ID).weekly is True
    assert nobody.post("/weekly/stop", params=link).status_code == 200
    settings = home.store.get_notify("jane", RESIDENT_ID)
    assert settings.weekly is False and settings.bedtime is True


def test_the_notification_script_covers_the_whole_site(home):
    res = TestClient(home.app, base_url=BASE).get("/sw.js")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/javascript")
    assert res.headers["cache-control"] == "no-cache"


def test_our_own_key_is_made_once(store):  # noqa: F811
    assert store.push_key(lambda: "first") == "first"
    assert store.push_key(lambda: "second") == "first"


def test_family_goes_back_to_the_home_they_were_looking_at(home):
    home.resident()
    ann, _ = home.helper()
    where = ann.get("/api/shared").json()["homes"][0]["id"]
    assert f'id="page-back" href="/shared#{where}"' in ann.get(f"/shared/notifications?home={where}").text
    assert f'id="page-back" href="/shared/notifications?home={where}"' in ann.get(f"/shared/week?home={where}").text
    assert 'id="page-back"' not in ann.get("/shared").text
