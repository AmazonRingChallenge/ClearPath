"""What Ring's certification checklist asks for: https://developer.amazon.com/docs/ring/certify.html#preflight-checklist"""

import time

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import press
from test_capture import DEVICE, motion, setup
from test_family import HALL, STAIRS, only_home, store  # noqa: F401
from test_family import Home as FamilyHome
from test_walking_routes import CREDS, JPEG, ROUTE

from clearpath.app import Deps, create_app
from clearpath.crypto import compute_nonce
from clearpath.events import MemoryEventQueue
from clearpath.images import MemoryImageStore
from clearpath.ring_client import OAUTH_TOKEN_URL, RelinkRequired, RingAuth, RingClient, RingError
from clearpath.store import Camera, MemoryStore, TokenRecord, WalkingRoute
from clearpath.tokens import ask_ring, get_valid_auth
from clearpath.worker import handle_event


class Ring:
    """Answers the list of devices, or `answers` first."""

    def __init__(self, *devices, answers=()):
        self.devices, self.answers, self.calls, self.slept = devices, list(answers), [], []
        http = httpx.Client(transport=httpx.MockTransport(self.handle))
        self.client = RingClient("c", "s", "ClearPath/test", http, sleep=self.slept.append)

    def handle(self, request):
        self.calls.append(request)
        if self.answers:
            return self.answers.pop(0)
        if str(request.url) == OAUTH_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "new-at", "refresh_token": "new-rt"})
        if request.url.path == "/v1/devices":
            return httpx.Response(200, json=self.listing())
        return httpx.Response(200, json={})

    def listing(self):
        data, included = [], []
        for id, name, online, configurations in self.devices:
            about = {"capabilities": {"video": {"codecs": ["avc"]}}, "status": {"online": online}, "configurations": configurations}
            links = {kind: {"data": {"type": kind, "id": f"{id}.{kind}"}} for kind in about}
            data.append({"id": id, "attributes": {"name": name}, "relationships": links})
            included += [{"type": k, "id": f"{id}.{k}", "attributes": v} for k, v in about.items()]
        return {"data": data, "included": included}


def busy(retry_after=None):
    return httpx.Response(429, headers={"Retry-After": retry_after} if retry_after else {})


def connected(**changes):
    memory = MemoryStore()
    memory.linked["jane"] = TokenRecord("jane", "at", "rt", int(time.time()) + 9999, 0, **changes)
    return memory


def app_for(ring, memory=None):
    app = create_app(Deps(memory or MemoryStore(), MemoryEventQueue(), ring.client, CREDS, MemoryImageStore()))
    return TestClient(app, base_url="https://testserver")


def link(browser, memory, account="jane", when=None):
    when = when or str(int(time.time() * 1000))
    data = {"nonce": compute_nonce(when, account, CREDS.hmac_signing_key), "time": when}
    memory.put_pending(TokenRecord(account, "at", "rt", int(time.time()) + 9999, 0, "j***e@example.com"))
    return data, press(browser, "/ring/link", data)


# ── When Ring is busy, or no longer takes our tokens ───────────────────────


@pytest.mark.parametrize(
    "answers,slept", [([busy()], [1]), ([busy(), busy(), busy()], [1, 2, 4]), ([busy("5")], [5]), ([busy("soon")], [1])]
)
def test_a_busy_ring_is_asked_again_a_little_later(answers, slept):
    ring = Ring(answers=answers)
    assert ring.client.list_devices(RingAuth("t", "h")) == []
    assert ring.slept == slept


def test_nobody_waits_long_for_a_busy_ring():
    ring = Ring(answers=[busy("60")])
    with pytest.raises(RingError) as failed:
        ring.client.list_devices(RingAuth("t", "h"))
    assert (failed.value.status, failed.value.retry_after, ring.slept) == (429, "60", [])


def test_a_token_that_stopped_early_is_replaced_once():
    memory, ring = connected(), Ring(answers=[httpx.Response(401)])
    assert ask_ring(memory, ring.client, "jane", ring.client.list_devices) == []
    assert ring.calls[-1].headers["Authorization"] == "Bearer new-at"
    refusing = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))))
    with pytest.raises(RelinkRequired):
        ask_ring(memory, refusing, "jane", refusing.list_devices)


@pytest.mark.parametrize("store", ["memory", "dynamo"], indirect=True)
def test_the_resident_is_told_when_ring_refuses_our_tokens(store):  # noqa: F811
    home = FamilyHome(store)
    margaret = home.resident()
    assert margaret.get("/api/cameras").json()["refused"] is False
    before = store.get_revision("margaret")
    refusing = Ring(answers=[httpx.Response(400)])
    with pytest.raises(RelinkRequired):
        get_valid_auth(store, refusing.client, "margaret", force_refresh=True)
    assert margaret.get("/api/cameras").json()["refused"] is True
    assert store.get_revision("margaret") != before or isinstance(store, MemoryStore)
    # Only about the tokens that were refused, and over as soon as a refresh works.
    get_valid_auth(store, Ring().client, "margaret", force_refresh=True)
    store.note_refused("margaret", "rt")
    assert margaret.get("/api/cameras").json()["refused"] is False


# ── Which cameras there are, and how they are doing ────────────────────────


def test_cameras_show_their_ring_name_and_what_is_in_the_way():
    ring = Ring(
        ("cam-1", "Hallway", True, {"motion_detection": {"enabled": "on"}, "e2e_encryption": {"enabled": False}}),
        ("cam-2", "Kitchen", False, {"motion_detection": {"enabled": "off"}, "e2e_encryption": {"enabled": True}}),
    )
    memory = MemoryStore()
    jane = app_for(ring, memory)
    link(jane, memory)
    memory.note_camera(Camera("jane", "cam-1"))
    fine = {"online": True, "encrypted": False, "motion_off": False}
    assert jane.get("/api/cameras/ring").json()["cameras"] == [
        {"id": "cam-1", "name": "Hallway", "listed": True, **fine},
        {"id": "cam-2", "name": "Kitchen", "listed": False, "online": False, "encrypted": True, "motion_off": True},
    ]
    assert "location" not in ring.calls[-1].url.params["include"]  # nothing here needs to know where they are


def test_the_page_after_connecting_says_what_comes_next():
    memory, ring = MemoryStore(), Ring()
    _, page = link(app_for(ring, memory), memory)
    for part in ('id="devices"', "connected.js", "What happens next", 'href="/setup"', "j***e@example.com"):
        assert part in page.text
    # Someone who only connects again has nothing to set up.
    memory.put_route(WalkingRoute("jane", "cam-1", 1000, ROUTE, 1))
    _, page = link(app_for(ring, memory), memory)
    assert "Your routes are still here" in page.text and "Nothing is saved yet" not in page.text


def test_opening_the_link_again_says_it_is_connected():
    memory, ring = MemoryStore(), Ring()
    jane = app_for(ring, memory)
    data, _ = link(jane, memory)
    assert "Already connected" in jane.get("/ring/link", params=data).text
    assert "Already connected" in press(jane, "/ring/link", data).text
    # Not in another browser, not with someone else's link, and not when Ring sent new tokens.
    stranger = TestClient(jane.app, base_url="https://testserver")
    assert "Already connected" not in stranger.get("/ring/link", params=data).text
    assert press(stranger, "/ring/link", data).status_code == 404
    other = {**data, "nonce": compute_nonce(data["time"], "bob", CREDS.hmac_signing_key)}
    assert "Already connected" not in jane.get("/ring/link", params=other).text
    memory.put_pending(TokenRecord("jane", "at2", "rt2", int(time.time()) + 9999, 0))
    assert "Already connected" not in jane.get("/ring/link", params=data).text


# ── A camera that ClearPath may no longer use ──────────────────────────────


def removed(device=HALL, account="margaret"):
    about = {"source": device, "source_type": "devices", "timestamp": int(time.time() * 1000)}
    return {"meta": {"account_id": account, "request_id": "r"}, "data": {"type": "device_removed", "attributes": about}}


class Capture:
    def __init__(self, images):
        self.images = images


@pytest.mark.parametrize("store", ["memory", "dynamo"], indirect=True)
def test_nothing_stays_of_a_removed_camera(store):  # noqa: F811
    home = FamilyHome(store)
    margaret = home.resident()
    sam_id, sam = home.helper(margaret, cameras=[HALL, STAIRS])
    home.find(HALL)
    stairs = home.find(STAIRS)
    store.put_camera(Camera("margaret", HALL, name="Hallway"))
    store.put_route(WalkingRoute("margaret", f"{HALL}/2", 1000, ROUTE, 1))
    for camera in (HALL, f"{HALL}/2", STAIRS):
        home.images.put_reference("margaret", camera, 1000, JPEG)
    ring = Ring((STAIRS, "Stairs", True, {}))
    for _ in range(2):  # Ring sends it once for each permission
        handle_event(removed(), store, Capture(home.images), ring=ring.client)
    assert [r.camera for r in store.list_routes("margaret")] == [STAIRS]
    assert HALL not in str(list(home.images.images)) and STAIRS in str(list(home.images.images))
    assert store.get_camera("margaret", HALL) is None
    assert store.get_member("margaret", sam_id).cameras == [STAIRS]
    assert [f["id"] for f in only_home(sam)["findings"]] == [stairs.id]


def test_a_camera_ring_still_lists_keeps_everything(store):  # noqa: F811
    home = FamilyHome(store)
    home.images.put_reference("margaret", HALL, 1000, JPEG)
    handle_event(removed(), store, Capture(home.images), ring=Ring((HALL, "Hall", False, {})).client)
    # Without an answer nobody knows, so nothing is deleted and the queue tries again.
    with pytest.raises(RingError):
        handle_event(removed(), store, Capture(home.images), ring=Ring(answers=[httpx.Response(500)]).client)
    assert {r.camera for r in store.list_routes("margaret")} == {HALL, STAIRS} and home.images.images


def test_a_picture_on_its_way_from_a_removed_camera_is_not_kept():
    _, memory, capture, _ = setup()
    put = capture.images.put

    def removed_meanwhile(key, content):
        memory.remove_camera("acct-1", DEVICE)
        put(key, content)

    capture.images.put = removed_meanwhile
    handle_event(motion(), memory, capture)
    assert capture.images.images == {}


# ── Who has looked ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("store", ["memory", "dynamo"], indirect=True)
def test_the_resident_sees_when_family_last_looked(store):  # noqa: F811
    home = FamilyHome(store)
    margaret = home.resident()
    sam_id, sam = home.helper(margaret)
    assert margaret.get("/api/family").json()["members"][0]["seen_at"] is None
    sam.get("/api/shared")
    seen = margaret.get("/api/family").json()["members"][0]["seen_at"]
    assert time.time() - seen < 60
    revision = store.get_revision("margaret")
    sam.get("/api/shared")  # the page asks all the time; that isn't written down each time
    assert store.get_revision("margaret") == revision


def test_help_says_which_ring_settings_matter_and_how_to_report_misuse():
    page = app_for(Ring()).get("/support").text
    for part in ("Smart Alerts", "motion zones", "End-to-end encryption", "misuses", 'href="/setup"', "web browser"):
        assert part in page
    assert "{camera_help}" not in page
