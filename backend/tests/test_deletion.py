import json
import re
import time

import boto3
import httpx
import pytest
from boto3.dynamodb.conditions import Key
from fastapi.testclient import TestClient
from moto import mock_aws

from helpers import press, remove

from clearpath.app import Deps, create_app
from clearpath.capture import ImageCapture
from clearpath.config import RingCredentials
from clearpath.crypto import compute_nonce
from clearpath.deletion import account_hash
from clearpath.jobs import FINISH_DELETION
from clearpath.events import SqsEventQueue
from clearpath.images import S3ImageStore, image_key
from clearpath.ring_client import OAUTH_TOKEN_URL, Image, RingClient
from clearpath.sessions import COOKIE
from clearpath.store import DynamoStore, RouteWatch, TokenRecord, WalkingRoute
from clearpath.worker import handle_event

CREDS = RingCredentials("client", "secret", "signing-key")
JPEG = b"\xff\xd8\xff\xe0picture"
JANE, BOB = "made-up-jane", "made-up-bob"


class World:
    """The real storage classes on simulated AWS, with made-up accounts and a fake Ring."""

    def __init__(self):
        self.table = boto3.resource("dynamodb").create_table(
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
        self.s3, self.sqs = boto3.client("s3"), boto3.client("sqs")
        self.s3.create_bucket(Bucket="images-test")
        self.queue_url = self.sqs.create_queue(QueueName="q")["QueueUrl"]
        self.store, self.images = DynamoStore("t", self.table), S3ImageStore("images-test", self.s3)
        self.queue = SqsEventQueue(self.queue_url, self.sqs)
        self.sent = []
        send = self.queue.send
        self.queue.send = lambda event, delay_seconds=0: (
            self.sent.append((event, delay_seconds)),
            send(event, delay_seconds),
        )
        self.ring_calls, self.ring_status = [], 200
        ring = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(self._ring)))
        self.capture = ImageCapture(self.store, ring, self.images)
        self.app = create_app(Deps(self.store, self.queue, ring, CREDS, self.images))

    def _ring(self, request):
        self.ring_calls.append(request)
        if str(request.url) == OAUTH_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "fresh", "refresh_token": "rt2"})
        return httpx.Response(self.ring_status, json={})

    def resident(self, account, expires_in=9999) -> TestClient:
        browser = TestClient(self.app, base_url="https://testserver")
        self.store.put_pending(TokenRecord(account, "at", "rt", int(time.time()) + expires_in, 0, "j***e@example.com"))
        t = str(int(time.time() * 1000))
        nonce = compute_nonce(t, account, CREDS.hmac_signing_key)
        assert press(browser, "/ring/link", {"nonce": nonce, "time": t}).status_code == 200
        self.store.put_pending(TokenRecord(account, "at", "rt", 0, 0))  # a second link in progress
        self.store.acquire_lock(account, "REFRESH_LOCK", 10)
        for taken_ms in (1000, 2000):
            self.images.put(image_key(account, "cam", taken_ms), JPEG)
        self.images.put_reference(account, "cam", 1000, JPEG)
        self.store.put_route(WalkingRoute(account, "cam", 1000, [(0.5, 0.5)], 1))
        self.store.put_watch(RouteWatch(account, "cam", "v", 1, version=1), expected_version=0)
        # Kinds of item this code has never heard of, as other features add them.
        for kind in ("ALERTS", "LOGIN#1", "MEMBER#1", "FSESSION#1", "TASK#1", "INVITES#1", "FINDING#1"):
            self.table.put_item(Item={"PK": f"ACCOUNT#{account}", "SK": kind, "email": "x@example.com"})
        self.ring_calls.clear()
        return browser

    def traces(self, account) -> list[str]:
        """Everything in storage that mentions the account."""
        items = [json.dumps(i, default=str) for i in self.table.scan()["Items"]]
        keys = [o["Key"] for o in self.s3.list_objects_v2(Bucket="images-test").get("Contents", [])]
        return [x for x in items + keys if account in x]

    def audit(self) -> list[dict]:
        return [i for i in self.table.scan()["Items"] if i["PK"].startswith("DELETION#")]


@pytest.fixture
def world(monkeypatch):
    for name, value in {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        yield World()


def delete(browser, confirm="yes"):
    return browser.post("/account/delete", data={"confirm": confirm} if confirm else {})


def test_everything_goes_and_the_resident_sees_proof(world):
    jane, bob = world.resident(JANE), world.resident(BOB)
    bobs = sorted(world.traces(BOB))
    assert len(world.traces(JANE)) == 17
    page = jane.get("/account/delete")
    assert page.status_code == 200 and "j***e@example.com" in page.text

    done = delete(jane)
    assert done.status_code == 200 and "Your account is deleted" in done.text and not re.search(r"{\w+}", page.text + done.text)
    assert world.traces(JANE) == []
    assert sorted(world.traces(BOB)) == bobs and bob.get("/account/delete").status_code == 200

    # The audit entry is matched by the reference on the page, and doesn't say whose account it was.
    [entry] = world.audit()
    assert entry["reference"] == re.search(r"CP-[0-9A-F]{12}", done.text)[0]
    assert entry["account_hash"] == account_hash(JANE) and entry["completed_at"] >= entry["requested_at"]
    assert entry["ttl"] > time.time() + 700 * 24 * 3600
    # Signed out here and in any copy of the cookie.
    assert COOKIE not in jane.cookies and jane.get("/account/delete").status_code == 401


def test_nothing_is_deleted_without_the_box_ticked_or_a_sign_in(world):
    jane = world.resident(JANE)
    before = len(world.traces(JANE))
    for confirm in ("", "no"):
        res = delete(jane, confirm)
        assert res.status_code == 400 and "Nothing was deleted" in res.text
    stranger = TestClient(world.app, base_url="https://testserver")
    assert delete(stranger).status_code == 401 and stranger.get("/account/delete").status_code == 401
    assert len(world.traces(JANE)) == before and world.audit() == []


def test_ring_is_asked_to_pause(world):
    delete(world.resident(JANE))
    [pause] = world.ring_calls
    assert pause.method == "PATCH" and json.loads(pause.content) == {"status": "awaiting"}
    assert pause.headers["Authorization"] == "Bearer at"


def test_an_expired_token_is_refreshed_for_the_pause_but_never_saved(world):
    delete(world.resident(JANE, expires_in=0))
    assert [c.method for c in world.ring_calls] == ["POST", "PATCH"]
    assert world.ring_calls[1].headers["Authorization"] == "Bearer fresh"
    assert world.traces(JANE) == []


def test_ring_being_down_does_not_matter(world):
    jane = world.resident(JANE)
    world.ring_status = 500
    assert "Your account is deleted" in delete(jane).text
    assert world.traces(JANE) == []


def test_the_worker_finishes_what_the_page_could_not(world, monkeypatch):
    jane = world.resident(JANE)
    real = world.images.delete_account

    def fail(_):
        raise RuntimeError("storage is down")

    monkeypatch.setattr(world.images, "delete_account", fail)
    page = delete(jane)
    assert "is being deleted" in page.text
    [(event, delay)] = world.sent
    assert event["data"]["type"] == FINISH_DELETION and delay > 29  # the API's time limit
    with pytest.raises(RuntimeError):  # so the queue delivers it again
        handle_event(event, world.store, world.capture)

    monkeypatch.setattr(world.images, "delete_account", real)
    handle_event(event, world.store, world.capture)
    assert world.traces(JANE) == []
    assert "Your account is deleted" in jane.get(page.url).text
    assert len(world.audit()) == 1


def test_the_safety_message_leaves_a_new_connection_alone(world):
    delete(world.resident(JANE))
    world.resident(JANE)
    before = len(world.traces(JANE))
    handle_event(world.sent[0][0], world.store, world.capture)
    assert len(world.traces(JANE)) == before


def test_if_the_request_cannot_be_queued_nothing_is_deleted(world):
    jane = world.resident(JANE)
    before = len(world.traces(JANE))

    def fail(*_, **__):
        raise RuntimeError("queue is down")

    world.queue.send = fail
    res = delete(jane)
    assert res.status_code == 503 and "nothing was deleted" in res.text
    assert len(world.traces(JANE)) == before


def test_removing_clearpath_in_ring_deletes_and_logs_once(world):
    world.resident(JANE)
    event = {"meta": {"account_id": JANE, "request_id": "r1"}, "data": {"type": "app_integration_removed"}}
    handle_event(event, world.store, world.capture)
    handle_event(event, world.store, world.capture)
    assert world.traces(JANE) == []
    [entry] = world.audit()
    assert entry["source"] == "ring" and entry["completed_at"]


def test_a_picture_saved_during_the_deletion_is_deleted(world, monkeypatch):
    jane = world.resident(JANE)
    put = world.images.put

    def deleted_just_before(key, content):
        delete(jane)
        put(key, content)

    monkeypatch.setattr(world.images, "put", deleted_just_before)
    now = int(time.time() * 1000) + 2000  # after the account was connected
    monkeypatch.setattr(world.capture, "_fetch", lambda *a: Image(JPEG, "image/jpeg", now))
    assert world.capture.after_motion(JANE, "cam", now) is None
    assert world.traces(JANE) == []


def test_unknown_references_show_nothing(world):
    browser = TestClient(world.app, base_url="https://testserver")
    for reference in ("", "CP-000000000000", "../x", "RING-000000000000"):
        assert browser.get("/account/deleted", params={"reference": reference}).status_code == 404


def test_more_items_than_one_page_holds(world):
    with world.table.batch_writer() as batch:
        for i in range(30):
            batch.put_item(Item={"PK": f"ACCOUNT#{JANE}", "SK": f"X#{i}", "blob": "x" * 50_000})
    remove(world.store, JANE)
    assert world.table.query(KeyConditionExpression=Key("PK").eq(f"ACCOUNT#{JANE}"))["Count"] == 0
