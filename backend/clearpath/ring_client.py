"""Thin HTTP client for the Ring Appstore (Amazon Vision) API.

There is no official SDK. Every call sends User-Agent and Hardware_Id
(missing headers get 406 from Ring's firewall); user calls add a Bearer token.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .crypto import account_hardware_id, app_hardware_id

OAUTH_TOKEN_URL = "https://oauth.ring.com/oauth/token"  # noqa: S105
API_BASE_URL = "https://api.amazonvision.com"
DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# A refresh in all, however slowly the answer arrives. It has to end before its lock does (tokens.py).
REFRESH_SECONDS = 20
# When Ring says it's too busy (429): wait 1, 2 and 4 seconds, or as long as Ring asks, but never past this
# many seconds in all. Someone may be waiting for the page, and a refresh has to end before its lock does.
BUSY_WAITS = (1, 2, 4)
BUSY_SECONDS = 8
MAX_REPLY_BYTES = 1_000_000
MAX_IMAGE_BYTES = 20_000_000


def error_code(body: str) -> str:
    """Ring's short code for what went wrong, such as "invalid_grant". Anything else in an answer could
    hold a token, an address or an id, and this ends up in the logs."""
    try:
        doc = json.loads(body[:10_000])
    except ValueError:
        return ""
    errors = doc.get("errors") if isinstance(doc, dict) else None
    first = errors[0] if isinstance(errors, list) and errors else doc
    code = (first.get("code") or first.get("error")) if isinstance(first, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z_-]{1,39}", code) else ""


class RingError(Exception):
    def __init__(self, label: str, status: int, body: str = "", retry_after: str | None = None):
        super().__init__(f"{label} failed: {status} {error_code(body) or ''}".rstrip())
        self.status = status
        self.retry_after = retry_after


class RelinkRequired(Exception):
    """Ring rejected the refresh token, or the link is gone. The resident must relink."""


@dataclass(frozen=True)
class RingAuth:
    access_token: str
    hardware_id: str

    @classmethod
    def for_account(cls, access_token: str, account_id: str) -> "RingAuth":
        return cls(access_token, account_hardware_id(account_id))


@dataclass(frozen=True)
class TokenResponse:
    access_token: str
    refresh_token: str
    expires_at: int  # epoch seconds

    @classmethod
    def from_json(cls, data: dict[str, Any], fallback_refresh: str | None = None) -> "TokenResponse":
        refresh = data.get("refresh_token") or fallback_refresh
        if not data.get("access_token") or not refresh:
            raise RingError("token response", 502, "")
        return cls(
            access_token=data["access_token"],
            refresh_token=refresh,
            expires_at=int(time.time()) + int(data.get("expires_in") or 14400),
        )


@dataclass(frozen=True)
class Image:
    content: bytes
    content_type: str | None
    timestamp_ms: int | None
    origin: str | None = None  # "recording" (a frame from video) or "snapshot" (a stored still)


class RingClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        user_agent: str,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.user_agent = user_agent
        self.http = http or httpx.Client(timeout=DEFAULT_TIMEOUT)
        self.sleep = sleep

    # ── helpers ────────────────────────────────────────────────────────────
    def _headers(self, hardware_id: str, access_token: str | None = None, **extra: str) -> dict[str, str]:
        headers = {"User-Agent": self.user_agent, "Hardware_Id": hardware_id, **extra}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    @staticmethod
    def _raise_for(label: str, res: httpx.Response) -> None:
        if res.is_success:
            return
        raise RingError(label, res.status_code, res.text, res.headers.get("Retry-After"))

    def _patiently(self, ask: Callable[[], httpx.Response]) -> httpx.Response:
        """Ask again when Ring is too busy. A request answered with 429 wasn't carried out, so that is safe."""
        started, waited = time.monotonic(), 0.0
        for wait in BUSY_WAITS:
            res = ask()
            if res.status_code != 429:
                return res
            asked = res.headers.get("Retry-After", "")
            wait = max(wait, int(asked)) if asked.isdigit() else wait
            if max(time.monotonic() - started, waited) + wait > BUSY_SECONDS:
                return res
            self.sleep(wait)
            waited += wait
        return ask()

    def _send(self, method: str, url: str, **request: Any) -> httpx.Response:
        return self._patiently(lambda: self.http.request(method, url, **request))

    def _read(self, method: str, url: str, seconds: float, max_bytes: int, **request: Any) -> httpx.Response:
        """A request with a limit on the whole answer. httpx's own timeouts start again with every piece."""
        deadline, parts, size = time.monotonic() + seconds, [], 0
        with self.http.stream(method, url, **request) as res:
            for part in res.iter_bytes():
                parts.append(part)
                size += len(part)
                if size > max_bytes:
                    raise RingError("answer too large", 502)
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("the whole answer took too long")
        headers = [(k, v) for k, v in res.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
        return httpx.Response(res.status_code, headers=headers, content=b"".join(parts), request=res.request)

    # ── OAuth ──────────────────────────────────────────────────────────────
    def exchange_code(self, code: str) -> TokenResponse:
        res = self._send(
            "POST",
            OAUTH_TOKEN_URL,
            headers=self._headers(app_hardware_id(self.client_id)),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        self._raise_for("token exchange", res)
        return TokenResponse.from_json(res.json())

    def refresh(self, refresh_token: str, account_id: str) -> TokenResponse:
        """Ring rotates refresh tokens: the caller must store the returned pair."""
        res = self._patiently(
            lambda: self._read(
                "POST",
                OAUTH_TOKEN_URL,
                REFRESH_SECONDS,
                MAX_REPLY_BYTES,
                headers=self._headers(account_hardware_id(account_id)),
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
            )
        )
        if res.status_code in (400, 401):
            raise RelinkRequired(f"refresh rejected: {res.status_code}")
        self._raise_for("token refresh", res)
        return TokenResponse.from_json(res.json(), fallback_refresh=refresh_token)

    # ── Users and app integrations ─────────────────────────────────────────
    def get_user_with_token(self, access_token: str) -> dict[str, Any]:
        """GET /v1/users/me right after exchange, before the account id is known."""
        res = self._send(
            "GET",
            f"{API_BASE_URL}/v1/users/me",
            headers=self._headers(app_hardware_id(self.client_id), access_token),
        )
        self._raise_for("users/me", res)
        return res.json()

    def complete_app_integration(self, auth: RingAuth, account_identifier: str, nonce: str) -> None:
        """POST (verifies the nonce, status 'awaiting') then PATCH status 'completed'."""
        url = f"{API_BASE_URL}/v1/accounts/me/app-integrations"
        headers = self._headers(auth.hardware_id, auth.access_token, **{"Content-Type": "application/json"})
        post = self._send("POST", url, headers=headers, json={"account_identifier": account_identifier, "nonce": nonce})
        self._raise_for("app-integrations POST", post)
        patch = self._send(
            "PATCH", url, headers=headers, json={"account_identifier": account_identifier, "status": "completed"}
        )
        self._raise_for("app-integrations PATCH", patch)

    def pause_app_integration(self, auth: RingAuth) -> None:
        """Back to status 'awaiting': Ring stops processing events, and the link stays until the resident removes it."""
        res = self._send(
            "PATCH",
            f"{API_BASE_URL}/v1/accounts/me/app-integrations",
            headers=self._headers(auth.hardware_id, auth.access_token, **{"Content-Type": "application/json"}),
            json={"status": "awaiting"},
        )
        self._raise_for("app-integrations pause", res)

    # ── Devices and media ──────────────────────────────────────────────────
    def list_devices(self, auth: RingAuth) -> list[dict[str, Any]]:
        """Devices with status, capabilities and configurations resolved from `included`. Ring could also say
        where each one is, but nothing here needs that."""
        res = self._send(
            "GET",
            f"{API_BASE_URL}/v1/devices",
            params={"include": "status,capabilities,configurations"},
            headers=self._headers(auth.hardware_id, auth.access_token),
        )
        self._raise_for("devices", res)
        doc = res.json()
        included = {(i.get("type"), i.get("id")): i.get("attributes") or {} for i in doc.get("included") or []}

        def related(device: dict[str, Any], rel: str) -> dict[str, Any] | None:
            ref = ((device.get("relationships") or {}).get(rel) or {}).get("data")
            return included.get((ref.get("type"), ref.get("id"))) if isinstance(ref, dict) else None

        devices = []
        for d in doc.get("data") or []:
            caps = related(d, "capabilities")
            configs = related(d, "configurations") or {}
            status = related(d, "status") or {}
            e2e = configs.get("e2e_encryption")
            motion = configs.get("motion_detection")
            devices.append(
                {
                    "id": d["id"],
                    "name": (d.get("attributes") or {}).get("name"),
                    "online": status.get("online"),
                    # Sensors have no media endpoints. A device is treated as a camera
                    # when its capabilities describe video. Verify on the real account.
                    "has_camera": bool(caps and caps.get("video")),
                    "e2e_encrypted": bool(e2e.get("enabled")) if isinstance(e2e, dict) else None,
                    "motion_off": isinstance(motion, dict) and motion.get("enabled") == "off",
                    "capabilities": caps,
                }
            )
        return devices

    def download_image(
        self,
        auth: RingAuth,
        device_id: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        at_ms: int | None = None,
        fmt: str = "jpeg",
        component_id: str | None = None,
    ) -> Image:
        """Fetch an image the camera already captured. Ring can't take one on demand.

        Either at_ms (within the last 180 days) or start_ms/end_ms for the latest
        image in a window of up to 24 hours. Ring answers 303 with a pre-signed URL,
        which must be fetched WITHOUT the bearer token. "No image" errors (416, 425)
        come from that second request.
        """
        if at_ms is not None:
            body: dict[str, Any] = {"type": "at_timestamp", "timestamp": at_ms}
        elif start_ms is not None and end_ms is not None:
            body = {"type": "latest_in_range", "start_timestamp": start_ms, "end_timestamp": end_ms}
        else:
            raise ValueError("pass at_ms, or both start_ms and end_ms")
        body["image_options"] = {"format": fmt}
        if component_id is not None:
            body["components"] = [{"component_id": str(component_id)}]

        # Not _send: capture.py waits longer than that when there is no image, or Ring is too busy.
        res = self.http.post(
            f"{API_BASE_URL}/v1/devices/{device_id}/media/image/download",
            headers=self._headers(auth.hardware_id, auth.access_token, **{"Content-Type": "application/json"}),
            json=body,
            follow_redirects=False,
        )
        if res.status_code != 303:
            self._raise_for("image download", res)
            raise RingError("image download", res.status_code)
        location = res.headers.get("Location")
        if not location or not location.startswith("https://"):
            raise RingError("image download", 502)

        media = self._read("GET", location, 30, MAX_IMAGE_BYTES, headers={"User-Agent": self.user_agent})
        if not media.is_success:
            # Don't log the pre-signed URL: it carries credentials.
            raise RingError("image fetch", media.status_code)
        ts = media.headers.get("x-media-timestamp")
        return Image(
            content=media.content,
            content_type=media.headers.get("content-type"),
            timestamp_ms=int(ts) if ts and ts.isdigit() else None,
            origin=media.headers.get("x-media-origin"),
        )
