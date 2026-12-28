import json
import time
from dataclasses import replace

import boto3
import httpx
import pytest
from moto import mock_aws

from helpers import remove

from clearpath.crypto import compute_nonce, mask_email, verify_webhook_signature
from clearpath.ring_client import RelinkRequired, RingAuth, RingClient
from clearpath.store import DynamoStore, MemoryStore, TokenRecord
from clearpath.tokens import get_valid_auth

ACCOUNT = "acct-1"


def ring_with(handler) -> RingClient:
    return RingClient("cid", "csecret", "ClearPath/test", httpx.Client(transport=httpx.MockTransport(handler)))


def test_nonce_is_base64url_without_padding():
    nonce = compute_nonce(1700000000000, "acct", "key")
    assert "=" not in nonce and "+" not in nonce and "/" not in nonce
    assert len(nonce) == 43


def test_webhook_signature_rejects_missing():
    assert not verify_webhook_signature(b"{}", None, "k")


@pytest.mark.parametrize(
    "email,masked",
    [("jane@example.com", "j***e@example.com"), ("jo@x.com", "j***@x.com"), (None, "ClearPath account")],
)
def test_mask_email(email, masked):
    assert mask_email(email) == masked


def test_refresh_rotates_and_saves_new_pair():
    store = MemoryStore()
    store.linked[ACCOUNT] = TokenRecord(ACCOUNT, "old-at", "old-rt", int(time.time()) + 60, 0)
    seen = []

    def handler(req):
        seen.append(dict(x.split("=") for x in req.content.decode().split("&")))
        return httpx.Response(200, json={"access_token": "new-at", "refresh_token": "new-rt", "expires_in": 14400})

    auth = get_valid_auth(store, ring_with(handler), ACCOUNT)
    assert auth.access_token == "new-at"
    assert store.get_linked(ACCOUNT).refresh_token == "new-rt"
    assert seen[0]["grant_type"] == "refresh_token" and seen[0]["refresh_token"] == "old-rt"
    # A fresh token is used as is, with no second refresh.
    assert get_valid_auth(store, ring_with(handler), ACCOUNT).access_token == "new-at"
    assert len(seen) == 1


def test_rejected_refresh_means_relink():
    store = MemoryStore()
    store.linked[ACCOUNT] = TokenRecord(ACCOUNT, "at", "rt", 0, 0)
    with pytest.raises(RelinkRequired):
        get_valid_auth(store, ring_with(lambda r: httpx.Response(401)), ACCOUNT)


def test_image_download_follows_303_without_bearer():
    calls = []

    def handler(req):
        calls.append(req)
        if req.url.host == "api.amazonvision.com":
            return httpx.Response(303, headers={"Location": "https://media.example/presigned?X-Amz-Signature=s"})
        return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg", "x-media-timestamp": "1700000000000"})

    img = ring_with(handler).download_image(RingAuth("tok", "hw"), "dev1", start_ms=1, end_ms=2)
    assert img.content.startswith(b"\xff\xd8") and img.timestamp_ms == 1700000000000
    assert json.loads(calls[0].content) == {
        "type": "latest_in_range",
        "start_timestamp": 1,
        "end_timestamp": 2,
        "image_options": {"format": "jpeg"},
    }
    assert calls[0].headers["Authorization"] == "Bearer tok"
    assert "Authorization" not in calls[1].headers


def test_list_devices_resolves_included():
    doc = {
        "data": [
            {"id": "cam", "attributes": {"name": "Hall"}, "relationships": {
                "capabilities": {"data": {"type": "capabilities", "id": "c1"}},
                "status": {"data": {"type": "status", "id": "s1"}}}},
            {"id": "sensor", "attributes": {"name": "Door"}, "relationships": {}},
        ],
        "included": [
            {"type": "capabilities", "id": "c1", "attributes": {"video": {"codecs": ["avc"]}}},
            {"type": "status", "id": "s1", "attributes": {"online": True}},
        ],
    }
    devices = ring_with(lambda r: httpx.Response(200, json=doc)).list_devices(RingAuth("t", "h"))
    assert [(d["id"], d["has_camera"], d["online"]) for d in devices] == [("cam", True, True), ("sensor", False, None)]


@mock_aws
def test_dynamo_store_end_to_end(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    table = ddb.create_table(
        TableName="t",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "StatusIndex",
            "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    store = DynamoStore("t", table=table)
    rec = TokenRecord(ACCOUNT, "at", "rt", 123, 1, "j***e@example.com")

    store.put_pending(rec)
    assert [r.account_id for r in store.list_pending()] == [ACCOUNT]
    store.note_completed(ACCOUNT, "2027-01-01")
    assert store.list_pending()[0].completed
    linked = store.promote_pending(ACCOUNT)
    assert linked == replace(rec, installed_at=linked.installed_at, consent="2027-01-01") and linked.installed_at > 0
    assert store.promote_pending(ACCOUNT) is None
    assert store.get_linked(ACCOUNT) == linked and store.list_pending() == []
    assert [r.account_id for r in store.list_linked()] == [ACCOUNT]

    newer = TokenRecord(ACCOUNT, "at2", "rt2", 456, 2)
    assert not store.replace_linked(newer, expected_refresh_token="wrong")
    assert store.replace_linked(newer, expected_refresh_token="rt")

    owner = store.acquire_lock(ACCOUNT, "EDIT_LOCK", 10)
    assert owner and store.acquire_lock(ACCOUNT, "EDIT_LOCK", 10) is None
    assert store.acquire_lock(ACCOUNT, "REFRESH_LOCK", 10)  # another lock
    store.release_lock(ACCOUNT, "EDIT_LOCK", "someone else")
    assert store.acquire_lock(ACCOUNT, "EDIT_LOCK", 10) is None
    store.release_lock(ACCOUNT, "EDIT_LOCK", owner)
    assert store.acquire_lock(ACCOUNT, "EDIT_LOCK", 10)

    assert not store.was_webhook_seen("r1")
    store.mark_webhook_seen("r1")
    assert store.was_webhook_seen("r1") and not store.was_webhook_seen("r2")

    remove(store, ACCOUNT)
    assert store.get_linked(ACCOUNT) is None
    assert table.query(KeyConditionExpression=boto3.dynamodb.conditions.Key("PK").eq(f"ACCOUNT#{ACCOUNT}"))["Items"] == []
