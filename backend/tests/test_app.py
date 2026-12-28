import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import press

from clearpath.app import Deps, create_app
from clearpath.config import RingCredentials
from clearpath.crypto import compute_nonce, compute_webhook_signature
from clearpath.events import MemoryEventQueue
from clearpath.ring_client import API_BASE_URL, OAUTH_TOKEN_URL, RingClient
from clearpath.store import MemoryStore, TokenRecord

CREDS = RingCredentials("client-123", "secret-456", "signing-key-789")
ACCOUNT = "ring-account-1"


class FakeRing:
    """Records requests and answers like Ring does."""

    def __init__(self):
        self.calls = []
        self.fail_patch = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        if url == OAUTH_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 14400})
        if url == f"{API_BASE_URL}/v1/users/me":
            return httpx.Response(200, json={"data": {"id": ACCOUNT, "attributes": {"email": "jane@example.com"}}})
        if url == f"{API_BASE_URL}/v1/accounts/me/app-integrations":
            if request.method == "PATCH" and self.fail_patch:
                return httpx.Response(500, text="boom")
            return httpx.Response(200, json={})
        return httpx.Response(404)


@pytest.fixture
def env():
    fake = FakeRing()
    ring = RingClient(CREDS.client_id, CREDS.client_secret, "ClearPath/test", httpx.Client(transport=httpx.MockTransport(fake.handler)))
    store, queue = MemoryStore(), MemoryEventQueue()
    client = TestClient(create_app(Deps(store=store, queue=queue, ring=ring, creds=CREDS)))
    return client, store, queue, fake


def now_ms() -> str:
    return str(int(time.time() * 1000))


def test_probes_and_homepage(env):
    client, *_ = env
    assert client.get("/").status_code == 200
    assert client.get("/oauth/token").status_code == 200
    assert client.get("/webhooks/ring").status_code == 200


def test_token_exchange_stores_pending_with_masked_identifier_only(env):
    client, store, _, fake = env
    res = client.post("/oauth/token", data={"code": "abc"})
    assert res.status_code == 200
    [pending] = store.list_pending()
    assert pending.account_id == ACCOUNT
    assert pending.refresh_token == "rt-1"
    assert pending.account_identifier == "j***e@example.com"
    # Required headers on every Ring call.
    for call in fake.calls:
        assert call.headers["User-Agent"] == "ClearPath/test"
        assert call.headers["Hardware_Id"]


def test_token_exchange_failure_is_5xx(env):
    _, store, _, _ = env
    ring_http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(400)))
    bad = TestClient(create_app(Deps(store, MemoryEventQueue(), RingClient("c", "s", "ua", ring_http), CREDS)))
    assert bad.post("/oauth/token", data={"code": "abc"}).status_code == 502
    assert store.list_pending() == []


def test_full_link_flow(env):
    client, store, _, fake = env
    client.post("/oauth/token", data={"code": "abc"})
    t = now_ms()
    nonce = compute_nonce(t, ACCOUNT, CREDS.hmac_signing_key)

    page = client.get("/ring/link", params={"nonce": nonce, "time": t})
    assert page.status_code == 200 and "Connect ClearPath" in page.text
    assert store.get_linked(ACCOUNT) is None  # nothing happens until the resident confirms

    res = press(client, "/ring/link", {"nonce": nonce, "time": t})
    assert res.status_code == 200, res.text
    assert store.get_linked(ACCOUNT).access_token == "at-1"
    assert store.list_pending() == []
    methods = [c.method for c in fake.calls if c.url.path.endswith("app-integrations")]
    assert methods == ["POST", "PATCH"]
    post = next(c for c in fake.calls if c.method == "POST" and c.url.path.endswith("app-integrations"))
    assert json.loads(post.content) == {"account_identifier": "j***e@example.com", "nonce": nonce}


def test_link_with_wrong_nonce_or_stale_time(env):
    client, store, *_ = env
    client.post("/oauth/token", data={"code": "abc"})
    t = now_ms()
    assert press(client, "/ring/link", {"nonce": "nope", "time": t}).status_code == 404
    old = str(int(time.time() * 1000) - 11 * 60 * 1000)
    nonce = compute_nonce(old, ACCOUNT, CREDS.hmac_signing_key)
    assert client.get("/ring/link", params={"nonce": nonce, "time": old}).status_code == 400
    assert press(client, "/ring/link", {"nonce": nonce, "time": old}).status_code == 400
    assert store.get_linked(ACCOUNT) is None


def test_link_keeps_pending_when_ring_fails(env):
    client, store, _, fake = env
    fake.fail_patch = True
    client.post("/oauth/token", data={"code": "abc"})
    t = now_ms()
    nonce = compute_nonce(t, ACCOUNT, CREDS.hmac_signing_key)
    assert press(client, "/ring/link", {"nonce": nonce, "time": t}).status_code == 502
    assert store.get_linked(ACCOUNT) is None
    assert len(store.list_pending()) == 1  # resident can retry


def _signed(body: dict) -> tuple[bytes, dict]:
    raw = json.dumps(body, separators=(",", ":")).encode()
    return raw, {"X-Signature": compute_webhook_signature(raw, CREDS.hmac_signing_key), "Content-Type": "application/json"}


def test_webhook_verifies_dedupes_and_enqueues(env):
    client, _, queue, _ = env
    event = {"meta": {"request_id": "req-1", "account_id": ACCOUNT}, "data": {"type": "motion_detected", "attributes": {"source": "cam"}}}
    raw, headers = _signed(event)
    assert client.post("/webhooks/ring", content=raw, headers=headers).json() == {"status": "accepted"}
    assert client.post("/webhooks/ring", content=raw, headers=headers).json() == {"status": "duplicate"}
    assert queue.events == [event]


def test_webhook_rejects_bad_signature(env):
    client, _, queue, _ = env
    raw, headers = _signed({"meta": {"request_id": "x"}})
    headers["X-Signature"] = "sha256=" + "0" * 64
    assert client.post("/webhooks/ring", content=raw, headers=headers).status_code == 401
    # Signature must cover the exact bytes: re-serialised JSON fails.
    _, good = _signed({"meta": {"request_id": "x"}})
    assert client.post("/webhooks/ring", content=b'{"meta": {"request_id": "x"}}', headers=good).status_code == 401
    assert queue.events == []


def test_webhook_enqueue_failure_allows_retry(env):
    client, store, queue, _ = env

    def boom(_):
        raise RuntimeError("sqs down")

    queue.send = boom
    raw, headers = _signed({"meta": {"request_id": "req-2"}, "data": {"type": "device_online"}})
    assert client.post("/webhooks/ring", content=raw, headers=headers).status_code == 503
    assert not store.was_webhook_seen("req-2")  # so Ring's retry gets through


def test_integration_removed_deletes_data():
    from clearpath.worker import handle_event

    store = MemoryStore()
    store.linked[ACCOUNT] = TokenRecord(ACCOUNT, "a", "r", 0, 0)
    handle_event({"meta": {"account_id": ACCOUNT}, "data": {"type": "app_integration_removed"}}, store)
    assert store.get_linked(ACCOUNT) is None
