import json
import logging
import time

import boto3
import httpx
import pytest
from moto import mock_aws

from clearpath import handlers
from clearpath.capture import ImageCapture, ImageNotReady
from clearpath.images import MemoryImageStore, S3ImageStore, image_key
from clearpath.logs import ExtraFieldsFormatter
from clearpath.ring_client import OAUTH_TOKEN_URL, RingClient
from clearpath.store import Camera, MemoryStore, TokenRecord
from clearpath.worker import handle_event

ACCOUNT, DEVICE = "acct-1", "cam-1"
EVENT_MS = 1_800_000_000_000
JPEG = b"\xff\xd8\xff\xe0picture"


class FakeRing:
    """Answers image requests with the queued statuses, then with an image.

    Like Ring, it reports missing media (416, 425) from the pre-signed URL, not the first request.
    """

    def __init__(self, *statuses, content=JPEG):
        self.statuses = list(statuses)
        self.content = content
        self.requests = []
        self.refreshes = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if str(req.url) == OAUTH_TOKEN_URL:
            self.refreshes += 1
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "new-rt", "expires_in": 14400})
        if req.url.host == "media.example":
            if "status" in req.url.params:
                return httpx.Response(int(req.url.params["status"]))
            headers = {"content-type": "image/jpeg", "x-media-timestamp": str(EVENT_MS + 2000)}
            return httpx.Response(200, content=self.content, headers=headers)
        self.requests.append(req)
        status = self.statuses.pop(0) if self.statuses else 303
        if status in (416, 425):
            return httpx.Response(303, headers={"Location": f"https://media.example/i?status={status}"})
        return httpx.Response(status, headers={"Location": "https://media.example/i?sig=secret"})


def setup(*statuses, images=True, **kwargs):
    fake = FakeRing(*statuses, **kwargs)
    ring = RingClient("cid", "sec", "ClearPath/test", httpx.Client(transport=httpx.MockTransport(fake)))
    store = MemoryStore()
    store.linked[ACCOUNT] = TokenRecord(ACCOUNT, "tok", "rt", int(time.time()) + 9999, 0)
    store.put_camera(Camera(ACCOUNT, DEVICE, allowed_until=EVENT_MS))  # chosen, for a very long time
    sleeps = []
    capture = ImageCapture(
        store, ring, MemoryImageStore() if images else None, sleep=sleeps.append, now=lambda: EVENT_MS / 1000 + 10
    )
    return fake, store, capture, sleeps


def motion(**attrs):
    attributes = {"source": DEVICE, "timestamp": EVENT_MS, "sub_type": "human", **attrs}
    return {"meta": {"account_id": ACCOUNT}, "data": {"type": "motion_detected", "attributes": attributes}}


def test_motion_saves_the_latest_image_since_the_event():
    fake, store, capture, sleeps = setup()
    handle_event(motion(), store, capture)
    assert capture.images.images == {image_key(ACCOUNT, DEVICE, EVENT_MS + 2000): JPEG}
    body = json.loads(fake.requests[0].content)
    assert body["type"] == "latest_in_range"
    assert (body["start_timestamp"], body["end_timestamp"]) == (EVENT_MS - 5000, EVENT_MS + 10_000)
    assert "components" not in body and sleeps == []


def test_waits_when_the_image_is_not_ready():
    _, store, capture, sleeps = setup(416, 425)
    handle_event(motion(), store, capture)
    assert len(capture.images.images) == 1 and sleeps == [3, 7]


def test_still_no_image_goes_back_to_the_queue_until_the_last_attempt():
    _, store, capture, _ = setup(*[416] * 8)
    with pytest.raises(ImageNotReady):
        handle_event(motion(), store, capture)
    handle_event(motion(), store, capture, last_attempt=True)
    assert capture.images.images == {}


def test_does_not_start_an_attempt_without_enough_time():
    fake, store, capture, _ = setup()
    with pytest.raises(ImageNotReady):
        handle_event(motion(), store, capture, seconds_left=lambda: 10)
    assert fake.requests == []


@pytest.mark.parametrize("status", [400, 403, 404, 406])
def test_refused_request_is_not_retried(status):
    fake, store, capture, sleeps = setup(status)
    handle_event(motion(), store, capture)
    assert len(fake.requests) == 1 and sleeps == [] and capture.images.images == {}


def test_expired_token_is_refreshed_once():
    fake, store, capture, _ = setup(401)
    handle_event(motion(), store, capture)
    assert fake.refreshes == 1 and len(capture.images.images) == 1
    assert fake.requests[1].headers["Authorization"] == "Bearer new"


def test_unreadable_content_is_not_saved():
    _, store, capture, _ = setup(content=b"encrypted")
    handle_event(motion(), store, capture)
    assert capture.images.images == {}


def test_works_without_a_bucket():
    _, store, capture, _ = setup(images=False)
    handle_event(motion(), store, capture)


def test_glass_break_and_unlinked_accounts_get_no_image():
    fake, store, capture, _ = setup()
    handle_event(motion(sub_type="glass_break"), store, capture)
    store.unlink(ACCOUNT)
    handle_event(motion(), store, capture)
    assert fake.requests == []


def test_multi_camera_device_gets_one_image_per_component():
    fake, store, capture, _ = setup()
    handle_event(motion(component_ids=["1", "2"]), store, capture)
    assert [json.loads(r.content)["components"] for r in fake.requests] == [
        [{"component_id": "1"}],
        [{"component_id": "2"}],
    ]
    assert len(capture.images.images) == 2


def test_removing_the_integration_deletes_only_that_accounts_images():
    _, store, capture, _ = setup()
    handle_event(motion(), store, capture)
    capture.images.put(image_key("acct-10", DEVICE, 1), JPEG)
    handle_event({"meta": {"account_id": ACCOUNT}, "data": {"type": "app_integration_removed"}}, store, capture)
    assert list(capture.images.images) == [image_key("acct-10", DEVICE, 1)]


@mock_aws
def test_s3_store_saves_and_deletes():
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="images-test")
    images = S3ImageStore("images-test", client=s3)
    images.put(image_key("a/b", DEVICE, 5), JPEG)
    images.put(image_key("other", DEVICE, 5), JPEG)
    saved = s3.get_object(Bucket="images-test", Key="images/a%2Fb/cam-1/5.jpg")
    assert saved["Body"].read() == JPEG and saved["ContentType"] == "image/jpeg"
    images.delete_account("a/b")
    assert [o["Key"] for o in s3.list_objects_v2(Bucket="images-test")["Contents"]] == ["images/other/cam-1/5.jpg"]


def test_worker_handler_returns_only_the_event_without_an_image(monkeypatch):
    _, store, capture, _ = setup(*[416] * 4)
    monkeypatch.setattr(handlers, "_store", lambda: store)
    monkeypatch.setattr(handlers, "_capture", lambda: capture)
    monkeypatch.setattr(handlers, "_ring", lambda: capture.ring)

    class Context:
        def get_remaining_time_in_millis(self):
            return 120_000

    def record(id_, payload, count="1"):
        return {"messageId": id_, "body": json.dumps(payload), "attributes": {"ApproximateReceiveCount": count}}

    online = {"meta": {}, "data": {"type": "device_online"}}
    event = {"Records": [record("m1", motion()), record("m2", online)]}
    assert handlers.worker_handler(event, Context()) == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert handlers.worker_handler({"Records": [record("m1", motion(), "2")]}, Context()) == {"batchItemFailures": []}
    assert len(capture.images.images) == 1


def test_logs_show_extra_fields_and_never_ring_urls():
    record = logging.LogRecord("n", logging.INFO, "f", 1, "event %s", ("received",), None)
    record.type = "device_online"
    line = ExtraFieldsFormatter(logging.Formatter("[%(levelname)s] %(message)s")).format(record)
    assert line == '[INFO] event received {"type": "device_online"}'
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
