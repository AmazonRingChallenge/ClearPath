"""The sample home: every page works on it, it says what it is, and it stays apart from real homes."""

import time

import pytest
from fastapi.testclient import TestClient
from helpers import press
from test_family import HALL, only_home, store  # noqa: F401
from test_family import Home as FamilyHome
from test_ring_certification import Ring
from test_walking_routes import CREDS

from clearpath import sample
from clearpath.app import Deps, create_app
from clearpath.emails import MemoryEmailSender
from clearpath.events import MemoryEventQueue
from clearpath.legal import Legal
from clearpath.push import MemoryPushSender
from clearpath.sample import HALLWAY, KITCHEN
from clearpath.sessions import COOKIE, SAMPLE_COOKIE
from clearpath.store import MemoryStore, is_sample, sample_until

both = pytest.mark.parametrize("store", ["memory", "dynamo"], indirect=True)
PAGES = ["/", "/routes", "/history", "/settings", "/alerts", "/notifications", "/week", "/family", "/learned", "/display", "/install"]
PAGES += ["/setup", "/setup/done", "/account/delete", "/device-code"]


class Visit:
    """Margaret, who has a real home, opens the sample one."""

    def __init__(self, store):
        self.home = FamilyHome(store)
        self.store, self.images, self.ring, self.emails = store, self.home.images, Ring(), MemoryEmailSender()
        deps = Deps(
            store, MemoryEventQueue(), self.ring.client, CREDS, self.images, self.emails, "https://clearpath.example",
            MemoryPushSender(), Legal(),
        )  # fmt: skip
        self.app = create_app(deps)
        self.browser = TestClient(self.app, base_url="https://testserver")
        self.browser.cookies.update(self.home.resident().cookies)
        self.before = dict(self.images.images)
        assert self.browser.post("/sample").status_code == 200
        self.id = self.account()

    def account(self):
        found = [a for a in self.accounts() if is_sample(a)]
        return found[-1] if found else None

    def accounts(self):
        if isinstance(self.store, MemoryStore):
            return sorted(self.store.linked)
        items = self.store.table.scan()["Items"]
        return sorted({i["PK"].removeprefix("ACCOUNT#") for i in items if i["PK"].startswith("ACCOUNT#")})


@both
def test_a_sample_home_shows_everything(store):  # noqa: F811
    visit = Visit(store)
    cameras = visit.browser.get("/api/cameras").json()
    assert cameras["account"] == "Sample home"
    hall, kitchen = cameras["cameras"]
    [box] = hall["routes"][0]["status"]["obstructions"]
    assert (hall["name"], kitchen["name"], box["name"]) == ("Hallway", "Kitchen", "box")
    assert kitchen["routes"][0]["status"]["obstructions"] == [] and not kitchen["routes"][0]["status"]["behind"]
    findings = visit.browser.get("/api/history").json()["findings"]
    assert findings[0]["id"] == box["id"] and len(findings) == 5
    assert "shoes" in visit.browser.get("/api/habits").json()["habits"][0]["text"].lower()
    assert [m["name"] for m in visit.browser.get("/api/family").json()["members"]] == ["Sam"]
    for camera in (hall, kitchen):
        for kind, times in (("picture", camera["pictures"]), ("reference", [camera["routes"][0]["taken_ms"]])):
            for taken_ms in times:
                shown = visit.browser.get(f"/api/{kind}", params={"camera": camera["id"], "taken_ms": taken_ms})
                assert shown.status_code == 200 and shown.content[:2] == b"\xff\xd8"
    ring = visit.browser.get("/api/cameras/ring").json()["cameras"]
    assert [(c["name"], c["online"]) for c in ring] == [("Hallway", True), ("Kitchen", True), ("Front porch", False)]
    assert visit.ring.calls == []


@both
def test_every_page_says_it_is_a_sample(store):  # noqa: F811
    visit = Visit(store)
    for page in PAGES:
        answer = visit.browser.get(page)
        assert answer.status_code == 200 and 'action="/sample/leave"' in answer.text, page
    assert visit.browser.get("/").text.count("Leave the sample") == 1
    real = visit.home.resident()
    assert all("Leave the sample" not in real.get(page).text for page in PAGES if page != "/week")


@both
def test_buttons_work_and_touch_only_the_sample(store):  # noqa: F811
    visit = Visit(store)
    browser = visit.browser
    routes, findings = store.list_routes("margaret"), store.list_findings("margaret")
    hall, kitchen = browser.get("/api/cameras").json()["cameras"]
    [box] = hall["routes"][0]["status"]["obstructions"]
    assert browser.post("/api/tasks", json={"finding": box["id"], "action": "handle"}).status_code == 200
    assert browser.post("/api/mistake", json={"finding": box["id"], "kind": "nothing"}).status_code == 200
    assert browser.get("/api/cameras").json()["cameras"][0]["routes"][0]["status"]["obstructions"] == []
    drawn = {"camera": KITCHEN, "route": "new", "taken_ms": kitchen["pictures"][0], "approved": True, "name": "To the fridge"}
    drawn["points"] = [[0.3, 0.5], [0.6, 0.5], [0.7, 0.9], [0.2, 0.9]]
    assert browser.put("/api/route", json=drawn).status_code == 200
    assert browser.get("/api/route/new-view", params={"camera": KITCHEN}).status_code == 200
    assert browser.post("/api/camera", json={"camera": sample.PORCH, "use": True}).status_code == 200
    assert browser.post("/api/camera", json={"camera": HALLWAY, "off": True}).status_code == 200
    [hall] = [c for c in browser.get("/api/cameras").json()["cameras"] if c["id"] == HALLWAY]
    assert hall["off"] and hall["pictures"] == []
    # An invited person sees it in their own browser, and never by email.
    invited = {"name": "Ann", "home_name": "Sample home", "cameras": [KITCHEN], "pictures": True, "email": "ann@example.com"}
    invite = browser.post("/api/family", json=invited).json()
    assert invite["emailed"] is False
    ann = TestClient(visit.app, base_url="https://testserver")
    assert ann.post("/api/join", json={"token": invite["token"]}).status_code == 200
    assert only_home(ann)
    asked = ann.put("/api/shared/alerts", json={"every_days": 1, "email": "ann@example.com"})
    assert asked.status_code == 409 and "sample" in asked.json()["detail"]
    for path in ("/alerts/address", "/alerts/test"):
        answer = browser.post(path, data={"email": "someone@example.com"})
        assert answer.status_code == 409 and "sends no emails" in answer.text
    assert browser.post("/alerts/frequency", data={"every_days": "7"}).status_code == 200
    refused = browser.post("/account/delete", data={"confirm": "yes"})
    assert refused.status_code == 409 and store.get_linked("margaret")

    assert visit.emails.sent == [] and visit.images.images == visit.before and visit.ring.calls == []
    assert (store.list_routes("margaret"), store.list_findings("margaret")) == (routes, findings)


@both
def test_leaving_deletes_it_and_shows_the_real_home(store):  # noqa: F811
    visit = Visit(store)
    old = visit.browser.cookies.get(SAMPLE_COOKIE)
    assert visit.browser.get("/api/cameras").json()["account"] == "Sample home"
    visit.browser.post("/sample")  # not a second one
    assert len([a for a in visit.accounts() if is_sample(a)]) == 1
    assert "Leave the sample" not in visit.browser.post("/sample/leave").text
    assert [c["id"] for c in visit.browser.get("/api/cameras").json()["cameras"]][0] == HALL
    assert visit.account() is None
    visit.browser.cookies.set(SAMPLE_COOKIE, old)
    assert visit.browser.get("/api/cameras").json()["account"] != "Sample home"


@both
def test_a_sample_is_in_no_list_and_ends_after_a_day(store, monkeypatch):  # noqa: F811
    visit = Visit(store)
    assert [r.account_id for r in store.list_linked()] == ["margaret"] and store.linked_page() == (["margaret"], None)
    told = visit.browser.post("/api/tasks", json={"finding": store.list_findings(visit.id)[0].id, "action": "handle"})
    assert told.status_code == 200
    visit.browser.get("/notifications")
    if not isinstance(store, MemoryStore):
        items = [i for i in store.table.scan()["Items"] if i["PK"] == f"ACCOUNT#{visit.id}"]
        assert len(items) > 15 and all(i.get("ttl", 9e12) <= sample_until(visit.id) for i in items)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 24 * 60 * 60 + 5)
    assert store.get_linked(visit.id) is None
    assert visit.browser.get("/api/cameras").json()["account"] != "Sample home"


def test_only_someone_connected_can_open_one_and_not_endlessly(store):  # noqa: F811
    visit = Visit(store)
    stranger = TestClient(visit.app, base_url="https://testserver")
    assert stranger.post("/sample").status_code == 401 and SAMPLE_COOKIE not in stranger.cookies
    answers = []
    for _ in range(12):
        visit.browser.post("/sample/leave")
        answers.append(visit.browser.post("/sample").status_code)
    assert answers[0] == 200 and answers[-1] == 429


def test_a_code_from_the_sample_opens_the_sample_elsewhere(store):  # noqa: F811
    visit = Visit(store)
    page = visit.browser.post("/device-code").text
    code = page.split('<p class="code">')[1][:9]
    other = TestClient(visit.app, base_url="https://testserver")
    press(other, "/code", {"code": code})
    assert SAMPLE_COOKIE in other.cookies and COOKIE not in other.cookies
    assert "Leave the sample" in other.get("/").text


def test_the_offer_is_where_people_start(store):  # noqa: F811
    visit = Visit(store)
    assert 'action="/sample"' in visit.browser.get("/support").text
    assert not is_sample("sample-1") and not is_sample("margaret")
