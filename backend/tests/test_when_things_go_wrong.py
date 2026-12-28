"""What must still be true when something is cut off, comes twice, comes late, or comes from someone else."""

import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import press
from test_app import CREDS, FakeRing, _signed
from test_capture import DEVICE, EVENT_MS, motion, setup
from test_deletion import BOB, JANE, World, delete, world  # noqa: F401
from test_family import Home as FamilyHome
from test_family import store  # noqa: F401
from test_obstructions import BOX, MINUTE, START, picture
from test_obstructions import Home as Watched
from test_places import CAMERA
from test_walking_routes import Home, save

from clearpath import cameras, handlers, limits, metrics
from clearpath.app import Deps, create_app
from clearpath.crypto import compute_nonce
from clearpath.deletion import account_hash, delete_again
from clearpath.envelope import BadEvent, check_event
from clearpath.events import MemoryEventQueue
from clearpath.images import MemoryImageStore
from clearpath.jobs import CHECK_PICTURE, FAN_OUT, REFRESH, REMINDERS
from clearpath.legal import Legal
from clearpath.locks import Busy, held
from clearpath.logs import redact
from clearpath.ring_client import RingClient
from clearpath.store import Camera, Member, MemoryStore, TokenRecord, WalkingRoute
from clearpath.worker import handle_event

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "clearpath"


def app_with(store=None, queue=None, **deps):
    fake = FakeRing()
    ring = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(fake.handler)))
    app = create_app(Deps(store or MemoryStore(), queue or MemoryEventQueue(), ring, CREDS, MemoryImageStore(), **deps))
    return TestClient(app, base_url="https://testserver"), fake


def linked(store, *accounts, installed_at=1):
    for account in accounts:
        store.linked[account] = TokenRecord(account, "at", "rt", int(time.time()) + 9999, 0, installed_at=installed_at)


# ── Events from Ring ───────────────────────────────────────────────────────


def ring_event(kind="motion_detected", request_id="r-1", **attributes):
    meta = {"account_id": "jane", "request_id": request_id, "time": "2027-01-01T00:00:00Z"}
    return {"meta": meta, "data": {"type": kind, "attributes": {"source": "cam-1", **attributes}}}


def test_an_event_is_only_a_duplicate_once_it_is_on_the_queue():
    store, queue = MemoryStore(), MemoryEventQueue()
    client, _ = app_with(store, queue)
    raw, headers = _signed(ring_event())
    real, queue.send = queue.send, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cut off"))
    assert client.post("/webhooks/ring", content=raw, headers=headers).status_code == 503
    queue.send = real
    assert client.post("/webhooks/ring", content=raw, headers=headers).json() == {"status": "accepted"}
    assert client.post("/webhooks/ring", content=raw, headers=headers).json() == {"status": "duplicate"}
    assert len(queue.events) == 1


def test_an_event_that_cannot_be_marked_is_still_accepted(monkeypatch):
    store, queue = MemoryStore(), MemoryEventQueue()
    client, _ = app_with(store, queue)
    monkeypatch.setattr(store, "mark_webhook_seen", lambda _: (_ for _ in ()).throw(RuntimeError("no")))
    raw, headers = _signed(ring_event())
    assert client.post("/webhooks/ring", content=raw, headers=headers).status_code == 200 and len(queue.events) == 1


@pytest.mark.parametrize(
    "payload",
    [
        [], "text", {}, {"meta": {}}, {"meta": [], "data": {"type": "x"}},
        {"meta": {"account_id": "jane"}, "data": {"type": "motion_detected", "attributes": {}}},
        {"meta": {}, "data": {"type": "app_integration_removed"}},
        {"meta": {"account_id": "a" * 301}, "data": {"type": "device_online"}},
        {"meta": {"account_id": "jane"}, "data": {"type": "motion_detected", "attributes": {"source": "a\nb"}}},
        {"meta": {"account_id": "jane"}, "data": {"type": "clearpath.finish_deletion", "attributes": {}}},
    ],
)  # fmt: skip
def test_strange_events_are_refused_and_never_queued(payload):
    queue = MemoryEventQueue()
    client, _ = app_with(queue=queue)
    raw, headers = _signed(payload)
    assert client.post("/webhooks/ring", content=raw, headers=headers).status_code == 400
    assert queue.events == []


def test_new_kinds_of_event_and_fields_are_let_through():
    check_event({"meta": {"account_id": "jane", "new": 1}, "data": {"type": "brand_new", "attributes": [1, {"a": "b"}]}, "x": 1})
    check_event(ring_event(component_ids=["1", 2], timestamp=EVENT_MS, brand_new={}))
    with pytest.raises(BadEvent) as bad:
        check_event(ring_event(component_ids=["secret value"] * 11))
    assert "secret" not in str(bad.value)


def test_requests_that_are_too_large_are_refused():
    client, _ = app_with()
    raw, headers = _signed({**ring_event(), "x": "a" * 210_000})
    assert client.post("/webhooks/ring", content=raw, headers=headers).status_code == 413
    # Also without saying how long it is.
    assert client.post("/api/join", content=(b"a" * 50_000 for _ in range(30))).status_code == 413


# ── Connecting ─────────────────────────────────────────────────────────────


def connect(client, account="acct"):
    now = str(int(time.time() * 1000))
    return press(client, "/ring/link", {"nonce": compute_nonce(now, account, CREDS.hmac_signing_key), "time": now})


def test_connecting_can_be_finished_after_our_side_failed(monkeypatch):
    store = MemoryStore()
    client, ring = app_with(store)
    client.post("/oauth/token", data={"code": "abc"})
    [pending] = store.list_pending()
    promote = store.promote_pending
    monkeypatch.setattr(store, "promote_pending", lambda _: (_ for _ in ()).throw(RuntimeError("table is down")))
    assert connect(client, pending.account_id).status_code == 502
    monkeypatch.setattr(store, "promote_pending", promote)
    assert connect(client, pending.account_id).status_code == 200
    # Ring would refuse to be told twice.
    assert [c.method for c in ring.calls if c.url.path.endswith("app-integrations")] == ["POST", "PATCH"]
    link = store.get_linked(pending.account_id)
    assert link.installed_at and link.consent == "draft"


@pytest.mark.parametrize("late", [True, False])
def test_a_late_removal_only_takes_what_is_older(world, late):
    world.resident(JANE)
    kept = len(world.traces(JANE))
    link = world.store.get_linked(JANE)
    moment = time.gmtime(link.installed_at + (-60 if late else 60))
    event = {
        "meta": {"account_id": JANE, "request_id": "r", "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", moment)},
        "data": {"type": "app_integration_removed"},
    }
    if not late:
        # "Never later than now" would keep it in this test, where the removal follows within a second.
        event["meta"]["time"] = None
    handle_event(event, world.store, world.capture)
    if late:
        assert world.store.get_linked(JANE) == link
        assert len(world.traces(JANE)) >= kept - 7  # the made-up items have no date, so they count as old
        assert world.images.list_pictures(JANE)
    else:
        assert world.traces(JANE) == []


# ── Forms before there is a sign-in ────────────────────────────────────────


def test_another_website_cannot_connect_someone_to_an_account_that_is_not_theirs():
    store = MemoryStore()
    client, _ = app_with(store)
    client.post("/oauth/token", data={"code": "abc"})
    account = store.list_pending()[0].account_id
    now = str(int(time.time() * 1000))
    form = {"nonce": compute_nonce(now, account, CREDS.hmac_signing_key), "time": now}
    # Without our cookie, with a made-up one, or sent from another website.
    asked = client.post("/ring/link", data=form)
    assert asked.status_code == 403 and "Please press Connect here" in asked.text
    assert client.post("/ring/link", data={**form, "form_token": "x" * 43}).status_code == 403
    assert press(client, "/ring/link", form, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert store.get_linked(account) is None
    # The page itself works, as a browser would send it.
    page = client.get("/ring/link", params=form)
    token = re.search(r'name="form_token" value="([^"]+)"', page.text)[1]
    assert client.post("/ring/link", data={**form, "form_token": token}).status_code == 200


# ── How often ──────────────────────────────────────────────────────────────


def test_guessing_codes_and_connecting_are_slowed_down(monkeypatch):
    client, _ = app_with()
    monkeypatch.setattr(limits, "LINK", limits.Rate("link", 3, 600))
    assert [connect(client).status_code for _ in range(4)] == [404, 404, 404, 429]
    res = connect(client)
    assert 0 < int(res.headers["Retry-After"]) <= 600 and "wait a few minutes" in res.text


def test_counting_never_stores_who_it_was(store):
    limiter = limits.Limiter(store, "key")
    rate = limits.Rate("x", 2, 600)
    limiter.check(rate, "203.0.113.9")
    limiter.check(rate, "203.0.113.9")
    limiter.check(rate, "203.0.113.10")
    with pytest.raises(limits.TooMany):
        limiter.check(rate, "203.0.113.9")
    kept = str(vars(store)) if isinstance(store, MemoryStore) else str(store.table.scan()["Items"])
    assert "203.0.113" not in kept


# ── Only the cameras the resident chose ────────────────────────────────────


def test_a_camera_nobody_chose_is_only_listed():
    fake, store, capture, _ = setup()
    store.cameras.clear()
    handle_event(motion(), store, capture)
    assert fake.requests == [] and capture.images.images == {}
    assert [c.camera for c in store.list_cameras("acct-1")] == [DEVICE]


def test_a_route_or_a_choice_lets_pictures_in_and_a_choice_runs_out():
    store = MemoryStore()
    linked(store, "jane")
    now = time.time()
    assert cameras.permission(store, "jane", CAMERA) is None
    store.put_camera(Camera("jane", CAMERA, allowed_until=int(now) + 60))
    assert cameras.permission(store, "jane", CAMERA, now)
    assert cameras.permission(store, "jane", f"{CAMERA}/lens-2", now)  # a choice covers every lens
    assert cameras.permission(store, "jane", CAMERA, now + 61) is None
    store.put_route(WalkingRoute("jane", CAMERA, 1, [(0.5, 0.5)], 1))
    assert cameras.permission(store, "jane", CAMERA, now + 61)
    store.put_camera(Camera("jane", CAMERA, off=True))
    assert cameras.permission(store, "jane", CAMERA, now) is None


@pytest.mark.parametrize("back_on", [False, True])
def test_a_picture_from_before_the_camera_was_turned_off_is_not_kept(back_on):
    _, store, capture, _ = setup()
    put = capture.images.put

    def turned_off_meanwhile(key, content):
        put(key, content)
        capture.images.delete_camera("acct-1", DEVICE)
        old = store.get_camera("acct-1", DEVICE)
        store.put_camera(replace(old, off=True, allowed_until=0, revision=old.revision + 1))
        if back_on:
            store.put_camera(replace(old, revision=old.revision + 1))
        put(key, content)  # the slow save lands last

    capture.images.put = turned_off_meanwhile
    handle_event(motion(), store, capture)
    assert capture.images.images == {}


def test_choosing_a_camera_on_the_route_page():
    home = Home()
    jane = home.link("jane")
    home.store.note_camera(Camera("jane", CAMERA))
    [camera] = jane.get("/api/cameras").json()["cameras"]
    assert camera["chosen"] is False
    assert jane.post("/api/camera", json={"camera": CAMERA, "use": True}).status_code == 200
    assert jane.get("/api/cameras").json()["cameras"][0]["chosen"] is True
    allowed = home.store.get_camera("jane", CAMERA).allowed_until
    assert 0 < allowed - time.time() <= cameras.PREVIEW_SECONDS
    assert jane.post("/api/camera", json={"camera": CAMERA, "off": True}).status_code == 200
    assert jane.get("/api/cameras").json()["cameras"][0]["chosen"] is False


# ── Checking pictures ──────────────────────────────────────────────────────


def test_a_failed_check_is_tried_again_without_asking_ring_again(monkeypatch):
    _, store, capture, _ = setup()
    capture.queue = MemoryEventQueue()
    calls = []

    class Finder:
        def check(self, *args):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError("table is down")

    capture.finder = Finder()
    handle_event(motion(), store, capture)
    [again] = capture.queue.events
    assert again["data"]["type"] == CHECK_PICTURE and len(capture.images.images) == 1
    handle_event(again, store, capture)
    assert len(calls) == 2 and calls[0][:3] == calls[1][:3]


def test_an_alert_that_failed_is_sent_when_the_same_picture_is_checked_again(monkeypatch):
    monkeypatch.setattr("clearpath.store.time.time", lambda: START / 1000)
    home = Watched()
    home.see(1, picture(BOX))
    home.see(8, picture(BOX))
    told = []

    def tell(watch):
        told.append(watch.last_ms)
        if len(told) == 1:
            raise RuntimeError("email is down")

    taken = START + 15 * MINUTE
    with pytest.raises(RuntimeError):
        home.finder.check("jane", CAMERA, taken, picture(BOX), tell)
    [watch] = home.finder.check("jane", CAMERA, taken, picture(BOX), tell)
    assert told == [taken, taken] and len(watch.things) == 1 and watch.things[0].flagged_ms == taken
    assert len(home.store.list_findings("jane")) == 1


# ── Work for every home ────────────────────────────────────────────────────


class Context:
    def __init__(self, *seconds):
        self.seconds = list(seconds)

    def get_remaining_time_in_millis(self):
        return 1000 * (self.seconds.pop(0) if len(self.seconds) > 1 else self.seconds[0])


@pytest.fixture
def lambdas(monkeypatch):
    store, queue = MemoryStore(), MemoryEventQueue()
    _, _, capture, _ = setup()
    capture.store = store
    for name, value in {"_store": store, "_queue": queue, "_ring": None, "_capture": capture, "_reminders": object()}.items():
        monkeypatch.setattr(handlers, name, lambda value=value: value)
    return store, queue


def test_every_home_gets_its_own_message_also_when_time_runs_out(lambdas):
    store, queue = lambdas
    homes = [f"home-{n:03}" for n in range(250)]
    linked(store, *homes)
    assert handlers.refresh_handler({}, Context(10)) == {"queued": 100}  # one page, then no time left
    *first, more = queue.events
    assert more["data"]["type"] == FAN_OUT
    done = {e["meta"]["account_id"] for e in first}
    while queue.events:
        event = queue.events.pop()
        if event["data"]["type"] == FAN_OUT:
            record = {"messageId": "m", "body": json.dumps(event), "attributes": {"ApproximateReceiveCount": "1"}}
            assert handlers.worker_handler({"Records": [record]}, Context(10)) == {"batchItemFailures": []}
        else:
            assert event["data"]["type"] == REFRESH
            done.add(event["meta"]["account_id"])
    assert done == set(homes)
    assert handlers.worker_handler(handlers.REMINDERS_EVENT, Context(100)) == {"homes": 250}
    assert {e["data"]["type"] for e in queue.events} == {REMINDERS}


def test_one_unreadable_message_does_not_hold_up_the_others(lambdas):
    records = [{"messageId": "bad", "body": "{"}, {"messageId": "odd", "body": '{"meta": 1, "data": []}'}]
    assert handlers.worker_handler({"Records": records}, Context(100)) == {"batchItemFailures": []}


def test_production_does_not_start_half_set_up(monkeypatch):
    monkeypatch.setattr(handlers, "_queue", MemoryEventQueue)
    monkeypatch.setenv("CLEARPATH_STAGE", "prod")
    monkeypatch.setenv("CLEARPATH_EVENTS_QUEUE_URL", "https://q")
    handlers._api.cache_clear()
    with pytest.raises(RuntimeError, match="CLEARPATH_POLICY_DATE"):
        handlers._api()


# ── Two at once ────────────────────────────────────────────────────────────


def test_a_lock_opens_only_for_its_holder(store):
    first = store.acquire_lock("jane", "X_LOCK", 30)
    assert first and store.acquire_lock("jane", "X_LOCK", 30) is None
    store.release_lock("jane", "X_LOCK", "someone else")
    assert store.acquire_lock("jane", "X_LOCK", 30) is None
    store.release_lock("jane", "X_LOCK", first)
    with held(store, "jane", "X_LOCK", seconds=30):
        with pytest.raises(Busy), held(store, "jane", "X_LOCK", seconds=30):
            pass
    assert store.acquire_lock("jane", "X_LOCK", 30)


def test_an_edit_made_on_an_old_page_is_refused():
    home = Home()
    jane = home.link("jane")
    for taken_ms in (1000, 2000):
        home.add_picture("jane", taken_ms)
    old = save(jane).json()
    assert save(jane, 2000, route=old["id"], version=old["version"]).status_code == 200
    stale = save(jane, 1000, route=old["id"], version=old["version"])
    assert stale.status_code == 409 and "another window" in stale.json()["detail"]
    body = {"camera": CAMERA, "route": old["id"], "version": old["version"]}
    assert jane.post("/api/route/remove", json=body).status_code == 409
    [route] = home.store.list_routes("jane")
    assert route.taken_ms == 2000


def test_two_routes_added_at_once_cannot_pass_the_limit(monkeypatch):
    home = Home()
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    monkeypatch.setattr("clearpath.walking_routes.limits_for", lambda _: limits.Limits(routes=1, routes_per_camera=1))
    codes = []
    tries = [threading.Thread(target=lambda: codes.append(save(jane, route="new").status_code)) for _ in range(4)]
    for one in tries:
        one.start()
    for one in tries:
        one.join()
    assert codes.count(200) == 1 and len(home.store.list_routes("jane")) == 1


# ── Invitations ────────────────────────────────────────────────────────────


def test_a_lost_answer_to_join_can_be_asked_for_again_by_the_same_browser_only(store, monkeypatch):
    home = FamilyHome(store)
    token = home.invite(home.resident()).json()["token"]
    mine, theirs = "a" * 48, "b" * 48
    phone = home.browser()
    assert phone.post("/api/join", json={"token": token, "attempt": mine}).status_code == 200
    phone.cookies.clear()  # the answer never arrived
    assert home.browser().post("/api/join", json={"token": token, "attempt": theirs}).status_code == 404
    assert home.browser().post("/api/join", json={"token": token}).status_code == 404
    assert phone.post("/api/join", json={"token": token, "attempt": mine}).status_code == 200
    assert phone.get("/api/shared").status_code == 200
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600)
    assert phone.post("/api/join", json={"token": token, "attempt": mine}).status_code == 404


def test_an_invitation_survives_a_sign_in_that_could_not_be_saved(monkeypatch):
    store = MemoryStore()
    store.add_member(Member("jane", "sam", "Sam", "Jane", ["cam-1"], True, invite_hash="h", invite_expires=10**11, created_at=1))
    monkeypatch.setattr(store.family_sessions.__class__, "__setitem__", lambda *a: (_ for _ in ()).throw(RuntimeError("no")))
    with pytest.raises(RuntimeError):
        store.accept_invite("jane", "sam", "h", "s", 60)
    monkeypatch.undo()
    assert store.accept_invite("jane", "sam", "h", "s", 60)


# ── Deleting ───────────────────────────────────────────────────────────────


def test_a_restored_backup_is_cleaned_again(world):
    jane = world.resident(JANE)
    world.resident(BOB)
    backup = world.table.scan()["Items"]
    assert "Your account is deleted" in delete(jane).text
    record = world.images.deletion_records()[0]
    assert record["account_hash"] == account_hash(JANE) and JANE not in str(record)
    for item in backup:
        world.table.put_item(Item=item)
    bobs = len(world.traces(BOB))
    assert delete_again(world.store, world.images, [JANE, BOB], really=False) == [record["reference"]]
    assert world.traces(JANE)
    assert delete_again(world.store, world.images, [JANE, BOB]) == [record["reference"]]
    assert world.traces(JANE) == [] and len(world.traces(BOB)) == bobs


def test_a_deletion_that_hangs_is_noticed(lambdas, monkeypatch, caplog):
    from clearpath.store import Deletion

    store, _ = lambdas
    counted = {}
    monkeypatch.setattr(metrics, "count", lambda name, n=1: counted.update({name: n}))
    store.put_deletion(Deletion("CP-1", "hash", "clearpath", int(time.time()) - 7200))
    store.put_deletion(Deletion("CP-2", "hash", "clearpath", int(time.time())))
    handlers.worker_handler(handlers.REMINDERS_EVENT, Context(100))
    assert counted["DeletionsOverdue"] == 1 and counted["RemindersRun"] == 1


# ── Logs, health and the pages Ring asks for ───────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "GET https://media.example/i?X-Amz-Signature=SECRET123",
        "https://clearpath.example/join#a.b.SECRET123",
        "Authorization: Bearer SECRET123abc",
        '{"refresh_token": "SECRET123"}',
        "client_secret=SECRET123&grant=x",
        "Invalid address jane.SECRET123@example.com",
    ],
)
def test_secrets_do_not_reach_the_log(text):
    assert "SECRET123" not in redact(text)
    assert redact("route checked for cam-1 at 12:00") == "route checked for cam-1 at 12:00"


def test_an_error_from_a_library_is_cleaned_too():
    from clearpath.logs import Redacted

    try:
        raise ValueError("Bearer SECRET123abc")
    except ValueError:
        import sys

        record = logging.LogRecord("x", 40, "f", 1, "failed for %s", ("jane@example.com",), sys.exc_info())
    Redacted().filter(record)
    said = logging.Formatter().format(record)
    assert "SECRET123" not in said and "jane@" not in said and "ValueError" in said


def test_ready_only_when_the_table_and_pictures_can_be_reached(monkeypatch):
    store = MemoryStore()
    client, _ = app_with(store)
    assert client.get("/readyz").status_code == 200
    monkeypatch.setattr(store, "ping", lambda: (_ for _ in ()).throw(RuntimeError("SECRET")))
    client, _ = app_with(store)
    res = client.get("/readyz")
    assert res.status_code == 503 and res.json() == {"status": "not ready"}
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("path", ["/privacy", "/terms", "/support"])
def test_the_legal_pages_say_draft_until_they_are_approved(path):
    client, _ = app_with()
    page = client.get(path)
    dated = path != "/support"
    assert page.status_code == 200 and ("This is a draft" in page.text) == dated and "to be added)" in page.text
    client, _ = app_with(legal=Legal("Example <Inc>", "help@example.com", "2027-02-01"))
    page = client.get(path).text
    assert "This is a draft" not in page and ("February 1, 2027" in page) == dated and "help@example.com" in page
    assert not re.search(r"\{\w+\}", page) and "<Inc>" not in page
    assert "a href" in page and 'href="/privacy"' in client.get("/").text


def test_the_offline_page_is_the_only_one_a_browser_keeps():
    client, _ = app_with()
    assert client.get("/offline").status_code == 200
    kept = re.findall(r'"(/[^"]*)"', (CODE / "static" / "sw.js").read_text().split("self.addEventListener")[0])
    assert kept == ["/offline", "/static/app.css", "/static/logo.svg", "/static/icons.svg", "/static/figtree.woff2"]
    assert all(client.get(path).status_code == 200 for path in kept)


# ── What we take from others ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "checksum"),
    [
        ("object_names.npz", "34b881c9994995c099a52979c9b9a0481434f7fde3fb82ac4b38e01573b4c617"),
        ("static/figtree.woff2", "85d7f36bea5381fb9d47b8bf214dcac04a358c7f8676cb186cf0ecbc4ca3968f"),
    ],
)
def test_files_from_elsewhere_are_the_ones_we_checked(name, checksum):
    """If you replaced one on purpose, update its checksum here."""
    assert hashlib.sha256((CODE / name).read_bytes()).hexdigest() == checksum


def test_everything_in_the_bundle_has_an_exact_version_and_checksum():
    lines = [x for x in (HERE.parent / "requirements.txt").read_text().splitlines() if re.match(r"\w", x)]
    assert len(lines) > 10 and all("==" in x for x in lines)
