"""Several routes on a camera, several cameras in a home, and several homes for one helper."""

import json
import time
from decimal import Decimal

import pytest
from helpers import remove
from test_family import HALL, JPEG, STAIRS, act, make_finding, now_ms, only_home, turn_on
from test_family import Home as FamilyHome
from test_family import store as store  # noqa: F401  (a fixture)
from test_obstructions import ACCOUNT, BOX, CAMERA, CLEAR, FAR_BOX, MINUTE, START, picture
from test_obstructions import Home as Watched
from test_obstructions import capture_with
from test_walking_routes import ROUTE, save
from test_walking_routes import Home as Linked

from clearpath import family, walking_routes
from clearpath.alerts import ObstructionAlerts
from clearpath.emails import MemoryEmailSender
from clearpath.images import S3ImageStore, image_key, reference_key
from clearpath.limits import Limits
from clearpath.places import Places
from clearpath.store import Camera, MemoryStore, WalkingRoute

NEAR = [(0.3, 0.55), (0.7, 0.55), (0.8, 0.95), (0.2, 0.95)]
FAR = [(0.4, 0.2), (0.62, 0.2), (0.64, 0.5), (0.36, 0.5)]


# ── What was saved before there could be several ───────────────────────────


def test_routes_and_findings_from_before_still_work(store, monkeypatch):  # noqa: F811
    if isinstance(store, MemoryStore):
        pytest.skip("only DynamoDB has old data")
    now = now_ms()
    ids = {"PK": "ACCOUNT#jane", "account_id": "jane", "camera": "cam-1"}
    points = [[0.4, 0.5], [0.6, 0.5], [0.8, 0.9], [0.2, 0.9]]
    # Exactly what earlier versions wrote.
    store.table.put_item(
        Item={**ids, "SK": "ROUTE#cam-1", "taken_ms": 1000, "points": json.dumps(points), "updated_at": 7, "also_clear": [2000]}
    )
    thing = {"mask": "bWFzaw==", "first_ms": 2000, "seen_ms": now, "counted_ms": now, "shift": [1, -2], "box": [0.4, 0.5, 0.6, 0.7]}
    thing |= {"sightings": 3, "covered": 0, "flagged_ms": 5000}
    [route] = store.list_routes("jane")
    assert route.version == "72403c153914dff9"  # what the earlier version computed, so nothing starts again
    watch = {"account_id": "jane", "camera": "cam-1", "route_version": route.version, "last_ms": now, "checked_ms": now}
    watch |= {"problem": None, "problem_count": 0, "things": [thing], "version": 4}
    store.table.put_item(Item={"PK": "ACCOUNT#jane", "SK": "WATCH#cam-1", "version": 4, "data": json.dumps(watch)})
    finding = {**ids, "id": "5000-bf61ec4a", "first_ms": 2000, "flagged_ms": 5000, "seen_ms": now, "ended_ms": 0}
    finding |= {"box": "[0.4, 0.5, 0.6, 0.7]", "ended": None, "ttl": Decimal(now // 1000 + 99999)}
    store.table.put_item(Item={**finding, "SK": "FINDING#5000-bf61ec4a"})

    store.table.put_item(Item={**ids, "SK": "TOKEN", "status": "linked", "access_token": "a", "refresh_token": "r", "expires_at": 0, "updated_at": 0})
    home = Linked()
    home.store.__dict__.clear()
    home.store.__class__, home.store.__dict__ = type(store), store.__dict__
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    [camera] = jane.get("/api/cameras").json()["cameras"]
    [shown] = camera["routes"]
    assert (camera["name"], shown["id"], shown["name"]) == ("Camera 1", "1", "Walking route")
    assert shown["also_clear"] == [2000] and shown["status"]["obstructions"][0]["id"] == "5000-bf61ec4a"
    [entry] = jane.get("/api/history").json()["findings"]
    assert (entry["id"], entry["route"], entry["where"]) == ("5000-bf61ec4a", "1", "")

    # A second route leaves the first exactly where it was.
    assert save(jane, route="new", name="Back door").status_code == 200
    assert [r.name for r in store.list_routes("jane")] == ["", "Back door"]
    assert store.get_watch("jane", "cam-1").version == 4 and not store.get_finding("jane", "5000-bf61ec4a").ended_ms
    assert jane.get("/api/history").json()["findings"][0]["where"] == "Walking route"


# ── Checking several routes with one picture ───────────────────────────────


@pytest.fixture
def two_routes():
    home = Watched()
    home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, NEAR, 1))
    home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, FAR, 1, route_id="far", name="Far", created_ms=5))
    return home


def open_routes(home):
    now = START // 1000 + 86_400
    return sorted(f.route_id for f in home.store.findings.values() if not f.ended_ms and f.expires_at > now)


def test_each_route_has_its_own_findings(two_routes, monkeypatch):
    monkeypatch.setattr("clearpath.store.time.time", lambda: START / 1000)
    for minute in (1, 8):
        assert len(two_routes.see(minute, picture(BOX, FAR_BOX))) == 2
    two_routes.see(15, picture(BOX, FAR_BOX))
    assert open_routes(two_routes) == ["1", "far"]
    two_routes.see(20, picture(FAR_BOX))
    assert open_routes(two_routes) == ["far"]


def test_one_thing_on_two_crossing_routes_is_two_findings(monkeypatch):
    monkeypatch.setattr("clearpath.store.time.time", lambda: START / 1000)
    home = Watched()
    [route] = home.store.list_routes(ACCOUNT)
    home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, route.points, 1, route_id="b", created_ms=5))
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    assert open_routes(home) == ["1", "b"]


def test_a_broken_route_does_not_stop_the_others(two_routes, monkeypatch):
    real = two_routes.finder._compare

    def compare(route, seen):
        if route.route_id == "1":
            raise RuntimeError("boom")
        return real(route, seen)

    monkeypatch.setattr(two_routes.finder, "_compare", compare)
    with pytest.raises(RuntimeError):  # so the first one is tried again
        two_routes.see(1, picture(BOX))
    assert two_routes.store.get_watch(ACCOUNT, CAMERA, "far") and not two_routes.store.get_watch(ACCOUNT, CAMERA, "1")


def test_a_route_removed_during_a_check_stays_removed(two_routes, monkeypatch):
    monkeypatch.setattr("clearpath.store.time.time", lambda: START / 1000)
    for minute in (1, 8):
        two_routes.see(minute, picture(FAR_BOX))
    real = two_routes.store.put_watch

    def put_watch(watch, expected_version):
        if watch.route_id == "far":
            two_routes.store.remove_route(ACCOUNT, CAMERA, "far")
        return real(watch, 0 if watch.route_id == "far" else expected_version)

    monkeypatch.setattr(two_routes.store, "put_watch", put_watch)
    assert [w.route_id for w in two_routes.see(15, picture(FAR_BOX))] == ["1"]
    assert two_routes.store.get_watch(ACCOUNT, CAMERA, "far") is None and open_routes(two_routes) == []


def test_alerts_are_remembered_for_each_route(store):  # noqa: F811
    """Two routes on one camera can flag something in the same picture."""
    from test_family import seen_now

    home = FamilyHome(store, MemoryEmailSender())
    _, sam = home.helper(home.resident())
    turn_on(home, sam)
    now = [2_000_000_000.0]
    alerts = ObstructionAlerts(store, home.emails, "https://clearpath.example", lambda: now[0])
    first, second = seen_now(), seen_now()
    second.route_id = "b"
    alerts.after_check(first)
    now[0] += 2 * 86_400
    alerts.after_check(first)
    assert len(home.emails.sent) == 1
    alerts.after_check(second)
    assert len(home.emails.sent) == 2


# ── Adding, naming and removing routes ─────────────────────────────────────


@pytest.fixture
def home():
    return Linked()


def routes(browser, index=0):
    return browser.get("/api/cameras").json()["cameras"][index]["routes"]


def post(browser, path, **body):
    return browser.post(path, json={"camera": CAMERA, **body})


def test_add_rename_and_remove_routes(home):
    jane = home.link("jane")
    for taken_ms in (1000, 2000):
        home.add_picture("jane", taken_ms)
    save(jane)
    second = save(jane, route="new", name="  Bed to   bathroom ").json()
    third = save(jane, 2000, route="new").json()
    assert [r["name"] for r in routes(jane)] == ["Walking route", "Bed to bathroom", "Route 2"]
    assert len({r["id"] for r in routes(jane)}) == 3

    # Changing one leaves the others alone.
    moved = [[0.3, 0.5], *ROUTE[1:]]
    assert save(jane, route=second["id"], points=moved).json()["name"] == "Bed to bathroom"
    assert [r["points"][0] for r in routes(jane)] == [[0.4, 0.5], [0.3, 0.5], [0.4, 0.5]]

    version = home.store.list_routes("jane")[2].version
    assert post(jane, "/api/route/name", route=third["id"], name="Kitchen").json()["name"] == "Kitchen"
    assert home.store.list_routes("jane")[2].version == version  # watching goes on
    assert post(jane, "/api/route/name", route=third["id"], name="Walking route").status_code == 409
    assert post(jane, "/api/route/name", route=third["id"], name="see evil.com").status_code == 422
    assert save(jane, route="new", name="Kitchen").status_code == 409

    assert post(jane, "/api/route/remove", route=second["id"]).status_code == 200
    assert post(jane, "/api/route/remove", route=second["id"]).status_code == 404
    assert save(jane, route=second["id"]).status_code == 404  # a page left open can't bring it back
    assert [r["name"] for r in routes(jane)] == ["Walking route", "Kitchen"]


def test_an_approved_picture_stays_while_any_route_uses_it(home):
    jane = home.link("jane")
    for taken_ms in (1000, 2000):
        home.add_picture("jane", taken_ms)
    save(jane)
    second = save(jane, route="new").json()["id"]
    kept = reference_key("jane", CAMERA, 1000)
    assert save(jane, 2000).status_code == 200  # the first route moves on to another picture
    assert kept in home.images.images
    assert post(jane, "/api/clear", route=second, taken_ms=2000, approved=True).status_code == 200
    assert post(jane, "/api/clear/remove", route=second, taken_ms=2000).status_code == 200
    assert reference_key("jane", CAMERA, 2000) in home.images.images
    assert post(jane, "/api/route/remove", route=second).status_code == 200
    assert kept not in home.images.images and reference_key("jane", CAMERA, 2000) in home.images.images


def test_what_was_flagged_on_a_removed_route_stays_in_the_history(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    save(jane)
    second = save(jane, route="new", name="Kitchen").json()["id"]
    finding = make_finding(home.store, "jane", CAMERA, now_ms())
    finding.route_id = second
    other = make_finding(home.store, "jane", CAMERA, now_ms() - 5)
    post(jane, "/api/clear", route="1", taken_ms=1000, approved=True)
    ended = {f["id"]: f["ended"] for f in jane.get("/api/history").json()["findings"]}
    assert ended == {finding.id: None, other.id: "restarted"}
    post(jane, "/api/route/remove", route=second)
    entry = next(f for f in jane.get("/api/history").json()["findings"] if f["id"] == finding.id)
    assert entry["ended"] == "removed"


def test_limits_stop_new_routes_only(home, monkeypatch):
    monkeypatch.setattr(walking_routes, "limits_for", lambda account: Limits(routes=3, routes_per_camera=2))
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    home.images.put(image_key("jane", "cam-2", 1000), JPEG)
    assert save(jane).status_code == 200 and save(jane, route="new").status_code == 200
    assert save(jane, route="new").status_code == 409  # for the camera
    assert save(jane, camera="cam-2").status_code == 200
    assert save(jane, camera="cam-2", route="new").status_code == 409  # for the account
    assert [c["can_add_route"] for c in jane.get("/api/cameras").json()["cameras"]] == [False, False]
    monkeypatch.setattr(walking_routes, "limits_for", lambda account: Limits(routes=1, routes_per_camera=1))
    assert save(jane).status_code == 200 and len(home.store.list_routes("jane")) == 3


def test_routes_and_cameras_need_the_residents_own_sign_in(home):
    jane, bob = home.link("jane"), home.link("bob")
    home.add_picture("jane", 1000)
    save(jane)
    for browser, status in ((bob, 404), (home.browser(), 401)):
        assert post(browser, "/api/route/remove", route="1").status_code == status
        assert post(browser, "/api/route/name", route="1", name="X").status_code == status
        assert post(browser, "/api/camera", off=True).status_code == status
    form = {"content": "{}", "headers": {"Content-Type": "text/plain"}}
    for path in ("/api/route/remove", "/api/route/name", "/api/camera"):
        assert jane.post(path, **form).status_code == 415
    assert len(routes(jane)) == 1


# ── Cameras ────────────────────────────────────────────────────────────────


def test_a_new_camera_does_not_rename_the_others(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    save(jane)

    def names():
        return {c["id"]: c["name"] for c in jane.get("/api/cameras").json()["cameras"]}

    home.images.put(image_key("jane", "a-cam", 1000), JPEG)  # sorts before cam-1
    assert names() == {CAMERA: "Camera 1", "a-cam": "Camera 2"}
    save(jane, camera="a-cam")
    home.images.put(image_key("jane", "0-cam", 1000), JPEG)
    assert names() == {CAMERA: "Camera 1", "a-cam": "Camera 2", "0-cam": "Camera 3"}
    assert post(jane, "/api/camera", name="Hallway").status_code == 200
    assert names()[CAMERA] == "Hallway"
    # Home offers to name the ones that aren't yet.
    assert [c["id"] for c in jane.get("/api/cameras").json()["cameras"] if c["named"]] == [CAMERA]
    assert jane.post("/api/camera", json={"camera": "a-cam", "name": "Hallway"}).status_code == 409
    assert jane.post("/api/camera", json={"camera": "nope", "name": "Hall"}).status_code == 404
    assert jane.get("/api/family").json()["cameras"] == [
        {"id": CAMERA, "name": "Hallway"},
        {"id": "a-cam", "name": "Camera 2"},
    ]


def test_where_says_only_what_is_needed():
    store = MemoryStore()

    def where(camera, route_id):
        return Places(store, "jane").where(camera, route_id)

    store.put_camera(Camera("jane", "a", "Hallway"))
    store.put_route(WalkingRoute("jane", "a", 1, ROUTE, 1))
    assert where("a", "1") == ""
    store.put_route(WalkingRoute("jane", "a", 1, ROUTE, 1, route_id="x", name="Bed to bathroom", created_ms=2))
    assert where("a", "x") == "Bed to bathroom"
    store.put_route(WalkingRoute("jane", "b", 1, ROUTE, 1, created_ms=3))
    assert (where("a", "x"), where("b", "1")) == ("Hallway, Bed to bathroom", "Camera 1")
    assert (where("a", "removed"), where("gone", "1")) == ("Hallway", "Another camera")


@pytest.mark.parametrize("store", ["memory", "dynamo"], indirect=True)
def test_turning_a_camera_off_deletes_what_it_had(store):  # noqa: F811
    home = FamilyHome(store)
    margaret = home.resident()
    sam_id, sam = home.helper(margaret, cameras=[HALL, STAIRS])
    hall, stairs = home.find(HALL), home.find(STAIRS)
    for camera in (HALL, STAIRS, f"{HALL}/2"):
        home.images.put_reference("margaret", camera, 1000, JPEG)
    assert margaret.post("/api/camera", json={"camera": HALL, "off": True}).json()["off"] is True
    assert {k.partition("margaret/")[2].rpartition("/")[0] for k in home.images.images} == {STAIRS, f"{HALL}/2"}
    assert [r.camera for r in store.list_routes("margaret")] == [STAIRS]
    assert store.get_finding("margaret", hall.id).ended == "removed" and not store.get_finding("margaret", stairs.id).ended_ms
    assert store.get_member("margaret", sam_id).cameras == [STAIRS]
    assert [f["id"] for f in only_home(sam)["findings"]] == [stairs.id]

    body = {"camera": HALL, "taken_ms": 1000, "points": ROUTE, "approved": True}
    assert margaret.put("/api/route", json=body).status_code == 409
    [camera] = [c for c in margaret.get("/api/cameras").json()["cameras"] if c["id"] == HALL]
    assert camera["off"] and camera["pictures"] == []
    assert margaret.post("/api/camera", json={"camera": HALL, "off": False}).json()["off"] is False
    remove(store, "margaret")
    assert store.list_cameras("margaret") == []


def test_no_pictures_are_fetched_from_a_camera_that_is_off():
    home = Watched()
    capture = capture_with(home.finder, home.store, home.images)
    home.store.put_camera(Camera(ACCOUNT, CAMERA, "Hall", off=True))
    before: dict = {}  # and what it had before is gone
    assert capture.after_motion(ACCOUNT, CAMERA, START) is None and home.images.images == before
    # Turned off while the picture was on its way.
    home.store.put_camera(Camera(ACCOUNT, CAMERA, "Hall"))
    fetch = capture._fetch

    def slow(*args):
        image = fetch(*args)
        home.store.put_camera(Camera(ACCOUNT, CAMERA, "Hall", off=True))
        return image

    capture._fetch = slow
    assert capture.after_motion(ACCOUNT, CAMERA, START) is None and home.images.images == before


def test_deleting_one_cameras_pictures_on_s3(monkeypatch):
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="images-test")
        images = S3ImageStore("images-test", client)
        for camera in ("dev", "dev/1", "dev-2"):
            images.put(image_key("jane", *camera.split("/")[:1], 5, *camera.split("/")[1:]), JPEG)
            images.put_reference("jane", camera, 5, JPEG)
        images.delete_camera("jane", "dev")
        assert sorted(images.list_pictures("jane")) == [("dev-2", 5), ("dev/1", 5)]
        assert images.get_reference("jane", "dev", 5) is None and images.get_reference("jane", "dev/1", 5)


# ── Several homes for one helper ───────────────────────────────────────────


@pytest.fixture
def town(store):  # noqa: F811
    """Sam helps Margaret, Harold and Ines."""
    home = FamilyHome(store, MemoryEmailSender())
    home.sam = home.browser()
    home.ids = {}
    for account in ("margaret", "harold", "ines"):
        if account != "margaret":
            home.link(account)
        invited = home.invite(home.resident(account), home_name=account.title()).json()
        joined = home.sam.post("/api/join", json={"token": invited["token"]})
        assert joined.json() == {"status": "joined", "home": invited["member"]["id"]}
        home.ids[account] = invited["member"]["id"]
    return home


def homes(browser):
    return [h["home_name"] for h in browser.get("/api/shared").json()["homes"]]


def test_one_helper_sees_every_home_that_invited_them(town):
    sam, ids = town.sam, town.ids
    assert homes(sam) == ["Harold", "Ines", "Margaret"]
    finding = town.find(account="margaret")
    assert homes(sam) == ["Margaret", "Harold", "Ines"]  # what needs a look comes first

    def picture(home):
        return sam.get("/api/shared/picture", params={"finding": finding.id, "home": home})

    assert picture(ids["margaret"]).content == JPEG + HALL.encode()
    # In another home, or without saying which, there is no such finding.
    assert picture(ids["harold"]).status_code == 404
    assert picture("").status_code == 401 and picture("margaret").status_code == 401
    assert act(sam, finding, "handle", f"/api/shared/tasks?home={ids['ines']}").status_code == 404
    assert act(sam, finding, "handle", f"/api/shared/tasks?home={ids['margaret']}").status_code == 200
    assert sam.get("/shared").status_code == 200
    assert homes(sam) == ["Margaret", "Harold", "Ines"]


def test_losing_one_home_leaves_the_others(town):
    sam, ids = town.sam, town.ids
    town.resident("harold").delete(f"/api/family/{ids['harold']}")
    assert homes(sam) == ["Ines", "Margaret"]
    assert sam.post("/api/shared/leave", params={"home": ids["ines"]}, json={}).status_code == 200
    assert homes(sam) == ["Margaret"] and only_home(sam)["id"] == ids["margaret"]
    assert town.store.list_members("ines") == [] and len(town.store.list_members("margaret")) == 1
    kept = sam.cookies[family.COOKIE]
    sam.post("/shared/sign-out", follow_redirects=False)
    assert family.COOKIE not in sam.cookies
    sam.cookies.set(family.COOKIE, kept)
    assert sam.get("/api/shared").status_code == 401


def test_a_helper_cannot_use_an_id_from_someone_elses_browser(town):
    _, ana = town.helper(town.resident("harold"), "Ana")
    finding = town.find(account="margaret")
    params = {"finding": finding.id, "home": town.ids["margaret"]}
    assert ana.get("/api/shared/picture", params=params).status_code == 401
    assert act(ana, finding, "resolve", f"/api/shared/tasks?home={town.ids['margaret']}").status_code == 401
    assert ana.post("/api/shared/leave", params={"home": town.ids["margaret"]}, json={}).status_code == 401


def test_joining_again_replaces_that_home_only(town):
    margaret = town.resident()
    token = margaret.post(f"/api/family/{town.ids['margaret']}/link", json={}).json()["token"]
    old = town.sam.cookies[family.COOKIE]
    assert town.sam.post("/api/join", json={"token": token}).status_code == 200
    assert len(homes(town.sam)) == 3 and town.sam.cookies[family.COOKIE] != old
    copy = town.browser()
    copy.cookies.set(family.COOKIE, old)
    assert len(homes(copy)) == 2  # the entry that was replaced no longer works


def test_a_full_browser_does_not_use_the_invitation_up(town, monkeypatch):
    monkeypatch.setattr(family, "MAX_HOMES", 3)
    town.link("omar")
    token = town.invite(town.resident("omar"), home_name="Omar").json()["token"]
    refused = town.sam.post("/api/join", json={"token": token})
    assert refused.status_code == 409 and "more homes" in refused.json()["detail"]
    assert homes(town.sam) == ["Harold", "Ines", "Margaret"]
    assert homes(town.join(token)) == ["Omar"]


def test_an_address_confirmed_for_one_home_works_for_the_next(town):
    sam, ids = town.sam, town.ids

    def alerts(home, email="sam@example.com"):
        body = {"every_days": 1, "email": email}
        return sam.put("/api/shared/alerts", params={"home": ids[home]}, json=body).json()["alerts"]

    assert alerts("margaret")["confirmed"] is False
    link = next(line for line in town.emails.sent[-1].text.splitlines() if "/shared/alerts/confirm?" in line).split()[-1]
    town.browser().post(link)
    town.emails.sent.clear()
    assert alerts("harold")["confirmed"] is True and town.emails.sent == []
    assert town.store.get_member("harold", ids["harold"]).alert_key  # for the link that stops them
    assert alerts("ines", "someone@example.com")["confirmed"] is False and len(town.emails.sent) == 1


def test_a_resident_can_help_in_another_home(town):
    omar = town.resident("ines")
    assert "you help with" not in omar.get("/").text
    token = town.invite(town.resident("harold"), "Ines", home_name="Harold").json()["token"]
    omar.post("/api/join", json={"token": token})
    assert "The home you help with" in omar.get("/").text and "Go to your own home" in omar.get("/shared").text
    assert "Go to your own home" not in town.sam.get("/shared").text
    assert town.sam.get("/", follow_redirects=False).headers["location"] == "/shared"


def test_family_hears_which_route_it_is(town):
    town.store.put_camera(Camera("margaret", HALL, "Hallway"))
    town.find(account="margaret")
    home = town.sam.get("/api/shared").json()["homes"][0]
    assert home["findings"][0]["where"] == "Hallway"


def test_five_routes_fit_in_one_worker_run():
    """The limit in limits.py must leave most of the worker's two minutes for fetching the picture."""
    home = Watched()
    extra = [START + i for i in range(1, 5)]
    for taken_ms in extra:
        home.images.put_reference(ACCOUNT, CAMERA, taken_ms, CLEAR)
    for i in range(5):
        home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, NEAR, 1, extra, str(i + 1), created_ms=i))
    started = time.monotonic()
    assert len(home.see(1, picture(BOX))) == 5
    assert time.monotonic() - started < 20
    assert MINUTE
