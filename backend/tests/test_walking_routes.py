import base64
import hashlib
import json
import logging
import time

import boto3
import httpx
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from helpers import press, remove

from clearpath import handlers
from clearpath.app import Deps, create_app
from clearpath.capture import ImageCapture
from clearpath.config import RingCredentials
from clearpath.crypto import compute_nonce
from clearpath.events import MemoryEventQueue
from clearpath.images import MemoryImageStore, S3ImageStore, image_key, reference_key
from clearpath.ring_client import RingClient
from clearpath.sessions import COOKIE
from clearpath.store import DynamoStore, MemoryStore, RouteWatch, TokenRecord, WalkingRoute, WatchedThing
from clearpath.walking_routes import route_problem
from clearpath.worker import handle_event

CREDS = RingCredentials("client", "secret", "signing-key")
CAMERA = "cam-1"
JPEG = b"\xff\xd8\xff\xe0picture"
ROUTE = [[0.4, 0.5], [0.6, 0.5], [0.8, 0.9], [0.2, 0.9]]


class Home:
    def __init__(self):
        self.store, self.images = MemoryStore(), MemoryImageStore()
        http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
        self.ring = RingClient("c", "s", "ua", http)
        self.app = create_app(Deps(self.store, MemoryEventQueue(), self.ring, CREDS, self.images))

    def browser(self) -> TestClient:
        return TestClient(self.app, base_url="https://testserver")

    def link(self, account: str) -> TestClient:
        """Finish account linking in a new browser, the way a resident does."""
        browser = self.browser()
        self.store.put_pending(TokenRecord(account, "at", "rt", int(time.time()) + 9999, 0, "j***e@example.com"))
        t = str(int(time.time() * 1000))
        nonce = compute_nonce(t, account, CREDS.hmac_signing_key)
        res = press(browser, "/ring/link", {"nonce": nonce, "time": t})
        assert res.status_code == 200 and "j***e@example.com" in res.text
        return browser

    def add_picture(self, account: str, taken_ms: int, content: bytes = JPEG) -> None:
        self.images.put(image_key(account, CAMERA, taken_ms), content)


@pytest.fixture
def home():
    return Home()


def save(browser, taken_ms=1000, **changes):
    body = {"camera": CAMERA, "taken_ms": taken_ms, "points": ROUTE, "approved": True, **changes}
    return browser.put("/api/route", json=body)


def test_linking_signs_in_with_a_locked_down_cookie(home):
    browser = home.link("jane")
    page = browser.get("/routes")
    assert page.status_code == 200 and "Choose a clear picture" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    cookie = page.headers["set-cookie"].lower()
    for flag in ("httponly", "secure", "samesite=lax", "path=/"):
        assert flag in cookie
    # Only a hash of the token is stored.
    token = browser.cookies[COOKIE].partition(".")[2]
    assert token and token not in str(home.store.sessions)


def test_a_failed_link_does_not_sign_in(home):
    browser = home.browser()
    t = str(int(time.time() * 1000))
    assert press(browser, "/ring/link", {"nonce": "wrong", "time": t}).status_code == 404
    assert COOKIE not in browser.cookies


def test_nothing_is_shown_without_signing_in(home):
    home.link("jane")
    home.add_picture("jane", 1000)
    stranger = home.browser()
    page = stranger.get("/routes")
    assert page.status_code == 401 and "Sign in through Ring" in page.text
    params = {"camera": CAMERA, "taken_ms": 1000}
    assert stranger.get("/api/cameras").status_code == 401
    assert stranger.get("/api/picture", params=params).status_code == 401
    assert stranger.get("/api/reference", params=params).status_code == 401
    assert save(stranger).status_code == 401

    # Naming Jane's account in the cookie isn't enough.
    for cookie in ("amFuZQ.guess", "amFuZQ", "amFuZQ.", "%%%.x", "."):
        res = home.browser().get("/api/cameras", headers={"Cookie": f"{COOKIE}={cookie}"})
        assert res.status_code == 401, cookie


def test_another_resident_never_sees_the_pictures(home):
    jane, bob = home.link("jane"), home.link("bob")
    home.add_picture("jane", 1000)
    assert save(jane).status_code == 200
    assert bob.get("/api/cameras").json()["cameras"] == []
    for camera in (CAMERA, "../jane/cam-1", "x/../../jane/cam-1", "cam-1/../../jane/cam-1"):
        for path in ("/api/picture", "/api/reference"):
            assert bob.get(path, params={"camera": camera, "taken_ms": 1000}).status_code == 404
        assert save(bob, camera=camera).status_code == 404


def test_choose_a_picture_and_save_a_route(home):
    jane = home.link("jane")
    for taken_ms in (1000, 3000, 2000):
        home.add_picture("jane", taken_ms)
    assert jane.get("/api/cameras").json() == {
        "account": "j***e@example.com",
        "refused": False,
        "cameras": [
            {
                "id": CAMERA,
                "name": "Camera 1",
                "named": False,
                "off": False,
                "chosen": False,
                "pictures": [3000, 2000, 1000],
                "routes": [],
                "can_add_route": True,
            }
        ],
    }
    picture = jane.get("/api/picture", params={"camera": CAMERA, "taken_ms": 2000})
    assert (picture.content, picture.headers["content-type"]) == (JPEG, "image/jpeg")
    assert picture.headers["cache-control"] == "no-store"

    assert save(jane, 2000).status_code == 200
    [camera] = jane.get("/api/cameras").json()["cameras"]
    drawn = {"id": "1", "name": "Walking route", "taken_ms": 2000, "points": ROUTE, "also_clear": [], "status": None}
    version = camera["routes"][0].pop("version")
    assert camera["routes"] == [{**drawn, "where": ""}] and camera["chosen"]
    # Another window still shows the old route.
    assert save(jane, 1000, version=version).status_code == 200
    late = save(jane, 3000, version=version)
    assert late.status_code == 409 and "another window" in late.json()["detail"]


def test_approved_picture_outlives_the_original_and_is_replaced(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    home.add_picture("jane", 2000)
    save(jane, 1000)
    home.images.images.pop(image_key("jane", CAMERA, 1000))  # the 7-day rule

    reference = {"camera": CAMERA, "taken_ms": 1000}
    assert jane.get("/api/reference", params=reference).content == JPEG
    moved = [[0.3, 0.5], *ROUTE[1:]]
    assert save(jane, 1000, points=moved).status_code == 200  # the drawing can still be adjusted
    assert home.store.list_routes("jane")[0].points[0] == (0.3, 0.5)

    assert save(jane, 2000).status_code == 200
    assert jane.get("/api/reference", params=reference).status_code == 404
    assert reference_key("jane", CAMERA, 2000) in home.images.images


def test_save_needs_approval_a_real_picture_and_json(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    assert save(jane, approved=False).status_code == 422
    assert save(jane, 9999).status_code == 404
    raw = json.dumps({"camera": CAMERA, "taken_ms": 1000, "points": ROUTE, "approved": True})
    # A form on another website can only send types like this one.
    assert jane.put("/api/route", content=raw, headers={"Content-Type": "text/plain"}).status_code == 415
    assert home.store.list_routes("jane") == []


@pytest.mark.parametrize(
    ("points", "problem"),
    [
        (ROUTE, None),
        ([[0.1, 0.2], [0.9, 0.2], [0.9, 0.9], [0.5, 0.5], [0.1, 0.9]], None),  # a bend is fine
        ([[0.4, 0.05], *ROUTE[1:]], "shaded strip"),
        ([[1.2, 0.5], *ROUTE[1:]], "inside the picture"),
        ([[float("nan"), 0.5], *ROUTE[1:]], "inside the picture"),
        ([ROUTE[0], ROUTE[2], ROUTE[1], ROUTE[3]], "cross"),
        ([[0.5, 0.5], [0.51, 0.5], [0.5, 0.51]], "too small"),
    ],
)
def test_route_shapes(points, problem):
    found = route_problem(points)
    assert found is None if problem is None else problem in found


def watch_with_obstruction(store, **changes) -> RouteWatch:
    [route] = store.list_routes("jane")
    thing = WatchedThing("bWFzaw==", 2000, 5000, 5000, (1, -2), [0.4, 0.5, 0.6, 0.7], sightings=3, flagged_ms=5000)
    new = WatchedThing("bWFzaw==", 5000, 5000, 5000, (1, -2), [0.1, 0.5, 0.2, 0.7])
    watch = RouteWatch("jane", CAMERA, route.version, 5000, 5000, things=[thing, new], version=1)
    for name, value in changes.items():
        setattr(watch, name, value)
    assert store.put_watch(watch, expected_version=0)
    return watch


def test_shows_what_was_found_until_the_route_changes(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    save(jane)
    watch_with_obstruction(home.store)

    def status():
        return jane.get("/api/cameras").json()["cameras"][0]["routes"][0]["status"]

    assert status() == {
        "behind": False,
        "checked_ms": 5000,
        "problem": None,
        "obstructions": [{"id": "5000-bf61ec4a", "box": [0.4, 0.5, 0.6, 0.7], "first_ms": 2000, "seen_ms": 5000, "sightings": 3, "name": None, "phrase": None}],
        "glare_gone": False,
        "watching": 1,
        "doubted": 0,
    }
    save(jane, points=[[0.3, 0.5], *ROUTE[1:]])
    assert status() is None


@pytest.mark.parametrize(("problem", "count", "shown"), [("night", 1, "night"), ("moved", 1, None), ("moved", 2, "moved")])
def test_says_the_camera_moved_only_after_a_second_picture(home, problem, count, shown):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    save(jane)
    watch_with_obstruction(home.store, problem=problem, problem_count=count)
    assert jane.get("/api/cameras").json()["cameras"][0]["routes"][0]["status"]["problem"] == shown


def test_approve_more_clear_pictures(home):
    jane, bob = home.link("jane"), home.link("bob")
    for taken_ms in range(1000, 9000, 1000):
        home.add_picture("jane", taken_ms)

    def clear(taken_ms, browser=jane, **changes):
        return browser.post("/api/clear", json={"camera": CAMERA, "taken_ms": taken_ms, "approved": True, **changes})

    def references():
        return sorted(int(k.rpartition("/")[2][:-4]) for k in home.images.images if k.startswith("reference/"))

    assert clear(2000).status_code == 404  # no route yet
    save(jane, 1000)
    assert clear(2000, approved=False).status_code == 422
    assert clear(9999).status_code == 404
    assert clear(2000, browser=bob).status_code == 404
    assert clear(2000, browser=home.browser()).status_code == 401
    form = jane.post("/api/clear", content="{}", headers={"Content-Type": "text/plain"})
    assert form.status_code == 415
    assert references() == [1000]

    watch_with_obstruction(home.store)
    assert clear(2000).status_code == 200
    assert jane.get("/api/cameras").json()["cameras"][0]["routes"][0]["status"] is None  # what was found is forgotten
    for taken_ms in (2000, 1000, 3000, 4000, 5000, 6000):
        assert clear(taken_ms).status_code == 200
    # The route's own picture stays, plus the newest four.
    assert home.store.list_routes("jane")[0].also_clear == [3000, 4000, 5000, 6000]
    assert references() == [1000, 3000, 4000, 5000, 6000]

    save(jane, 1000, points=[[0.3, 0.5], *ROUTE[1:]])  # only the drawing changes
    assert references() == [1000, 3000, 4000, 5000, 6000]
    save(jane, 7000)
    assert references() == [7000] and home.store.list_routes("jane")[0].also_clear == []


def test_sign_out_and_removal_end_the_session(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    save(jane)
    old_cookie = {"Cookie": f"{COOKIE}={jane.cookies[COOKIE]}"}
    assert jane.post("/sign-out", follow_redirects=False).headers["location"] == "/"
    assert COOKIE not in jane.cookies
    assert home.browser().get("/api/cameras", headers=old_cookie).status_code == 401

    jane = home.link("jane")
    removed = {"meta": {"account_id": "jane"}, "data": {"type": "app_integration_removed"}}
    handle_event(removed, home.store, ImageCapture(home.store, home.ring, home.images))
    assert jane.get("/routes").status_code == 401
    assert home.images.images == {} and home.store.list_routes("jane") == [] and home.store.sessions == {}


def test_expired_session_is_rejected(home):
    jane = home.link("jane")
    home.store.sessions = {k: time.time() - 1 for k in home.store.sessions}
    assert jane.get("/routes").status_code == 401


@mock_aws
def test_on_aws_through_the_lambda_handler(monkeypatch, caplog):
    """The same steps with DynamoDB, S3 and API Gateway's event format."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("CLEARPATH_TABLE", "t")
    monkeypatch.setenv("CLEARPATH_IMAGES_BUCKET", "images-test")
    monkeypatch.setenv("CLEARPATH_EVENTS_QUEUE_URL", "https://sqs.example/q")
    for name in ("RING_CLIENT_ID", "RING_CLIENT_SECRET", "RING_HMAC_SIGNING_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("RING_SECRET_ARN", raising=False)
    cached = (handlers._store, handlers._ring, handlers._images, handlers._queue, handlers._api, handlers.load_ring_credentials)
    for f in cached:
        f.cache_clear()
    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="images-test", CreateBucketConfiguration={"LocationConstraint": "us-east-2"})
    boto3.resource("dynamodb").create_table(
        TableName="t",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK", "status")],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "StatusIndex",
                "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )
    try:
        store, images = DynamoStore("t"), S3ImageStore("images-test")
        store.put_pending(TokenRecord("jane", "at", "rt", 0, 0))
        store.promote_pending("jane")
        store.put_session("jane", hashlib.sha256(b"tok").hexdigest(), 60)
        images.put(image_key("jane", CAMERA, 1000), JPEG)

        def call(method, path, query="", body=None):
            return handlers.api_handler(
                {
                    "version": "2.0",
                    "routeKey": "$default",
                    "rawPath": path,
                    "rawQueryString": query,
                    "cookies": [f"{COOKIE}=amFuZQ.tok"],
                    "headers": {"content-type": "application/json", "host": "x"},
                    "requestContext": {
                        "http": {"method": method, "path": path, "protocol": "HTTP/1.1", "sourceIp": "1.1.1.1"},
                        "stage": "$default",
                    },
                    "body": json.dumps(body) if body else None,
                    "isBase64Encoded": False,
                },
                None,
            )

        assert call("GET", "/static/routes.js")["statusCode"] == 200
        page = call("GET", "/routes")
        assert page["statusCode"] == 200 and page["cookies"]
        picture = call("GET", "/api/picture", f"camera={CAMERA}&taken_ms=1000")
        assert picture["isBase64Encoded"] and base64.b64decode(picture["body"]) == JPEG
        assert call("GET", "/api/picture", f"camera={CAMERA}&taken_ms=1")["statusCode"] == 404
        route = {"camera": CAMERA, "taken_ms": 1000, "points": ROUTE, "approved": True}
        assert call("PUT", "/api/route", body=route)["statusCode"] == 200
        [camera] = json.loads(call("GET", "/api/cameras")["body"])["cameras"]
        assert camera["pictures"] == [1000] and camera["routes"][0]["points"] == ROUTE

        # The worker's findings, and approving another picture.
        images.put(image_key("jane", CAMERA, 5000), JPEG)
        watch = watch_with_obstruction(store)
        assert store.get_watch("jane", CAMERA) == watch
        assert not store.put_watch(watch, expected_version=0) and store.put_watch(watch, expected_version=1)
        [camera] = json.loads(call("GET", "/api/cameras")["body"])["cameras"]
        assert camera["routes"][0]["status"]["obstructions"][0]["seen_ms"] == 5000
        clear = {"camera": CAMERA, "taken_ms": 5000, "approved": True}
        assert call("POST", "/api/clear", body=clear)["statusCode"] == 200
        assert store.list_routes("jane")[0].also_clear == [5000]

        old = store.put_route(WalkingRoute("jane", CAMERA, 2000, [(0.5, 0.5)], 1))
        assert old.taken_ms == 1000 and old.points[0] == (0.4, 0.5)

        remove(store, "jane")
        images.delete_account("jane")
        assert s3.list_objects_v2(Bucket="images-test")["KeyCount"] == 0
        assert store.list_routes("jane") == [] and call("GET", "/routes")["statusCode"] == 401
    finally:
        for f in cached:
            f.cache_clear()


def test_warns_when_the_bucket_would_delete_the_reference(caplog):
    class Client:
        def put_object(self, **_):
            return {"Expiration": 'expiry-date="Fri, 01 Jan 2027 00:00:00 GMT", rule-id="all"'}

    with caplog.at_level(logging.ERROR):
        S3ImageStore("b", client=Client()).put_reference("jane", CAMERA, 1000, JPEG)
    assert "lifecycle rule" in caplog.text
