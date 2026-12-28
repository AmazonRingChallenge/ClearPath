"""Sending notifications to phones and computers with Web Push. Nothing here knows about alerts.

The browser gives us an address at its maker's push service and two keys. We encrypt each
message for that browser (RFC 8291), so Apple, Google, Mozilla or Microsoft can deliver it
but not read it, and sign the request (RFC 8292, "VAPID") so they know it's from us.

A notification shows on a locked screen, so never put a camera picture in one.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .store import Device

log = logging.getLogger(__name__)

# The address comes from the browser, and we send requests to it. Only the real push services
# are allowed, so nobody can point us at anything else.
_SERVICES = re.compile(
    r"fcm\.googleapis\.com|([a-z0-9-]+\.)*push\.apple\.com|([a-z0-9-]+\.)*push\.services\.mozilla\.com"
    r"|([a-z0-9-]+\.)+notify\.windows\.com"
)
KEEP_SECONDS = 4 * 60 * 60  # how long the service keeps trying if the phone is off
TOKEN_SECONDS = 12 * 60 * 60  # the services allow at most 24 hours


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    url: str  # a path in ClearPath, opened when it's tapped
    tag: str  # a newer notification with the same tag replaces the older one


class Result(Enum):
    SENT = "sent"
    GONE = "gone"  # the person removed the app or its permission; forget this device
    FAILED = "failed"


class PushSender(Protocol):
    @property
    def public_key(self) -> str: ...  # browsers need it to sign up
    def send(self, device: Device, notification: Notification) -> Result: ...


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def usable_address(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    plain = url.scheme == "https" and port in (None, 443) and not url.username and not url.password
    return bool(plain and _SERVICES.fullmatch(url.hostname or ""))


def usable_keys(p256dh: str, auth: str) -> bool:
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(p256dh))
        return len(unb64(auth)) == 16
    except ValueError:
        return False


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def private_key(text: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(unb64(text), "big"), ec.SECP256R1())


def new_private_key() -> str:
    number = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
    return b64(number.to_bytes(32, "big"))


def _hkdf(salt: bytes, secret: bytes, info: bytes, length: int) -> bytes:
    return HKDF(hashes.SHA256(), length, salt, info).derive(secret)


def encrypt(
    content: bytes, p256dh: str, auth: str, *, key: ec.EllipticCurvePrivateKey | None = None, salt: bytes | None = None
) -> bytes:
    """One aes128gcm record that only this browser can read. `key` and `salt` are new each time, except in tests."""
    key, salt = key or ec.generate_private_key(ec.SECP256R1()), salt or os.urandom(16)
    theirs, ours = unb64(p256dh), _point(key.public_key())
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
    secret = _hkdf(unb64(auth), shared, b"WebPush: info\0" + theirs + ours, 32)
    content_key = _hkdf(salt, secret, b"Content-Encoding: aes128gcm\0", 16)
    nonce = _hkdf(salt, secret, b"Content-Encoding: nonce\0", 12)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(ours)]) + ours
    return header + AESGCM(content_key).encrypt(nonce, content + b"\x02", None)


def sign(key: ec.EllipticCurvePrivateKey, endpoint: str, contact: str, now: float) -> str:
    """The Authorization header."""
    url = urlsplit(endpoint)
    claims = {"aud": f"https://{url.netloc}", "exp": int(now) + TOKEN_SECONDS, "sub": contact}
    signed = ".".join(b64(json.dumps(part).encode()) for part in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    token = f"{signed}.{b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={token}, k={b64(_point(key.public_key()))}"


class WebPushSender:
    def __init__(self, key: str, contact: str, http: httpx.Client | None = None) -> None:
        """`contact` is an https or mailto address the push services can use to reach us."""
        self._key = private_key(key)
        self._contact = contact
        # Redirects stay off (httpx's default): they could lead away from the push services.
        self._http = http or httpx.Client(timeout=httpx.Timeout(6, connect=3))

    @property
    def public_key(self) -> str:
        return b64(_point(self._key.public_key()))

    def send(self, device: Device, notification: Notification) -> Result:
        service = urlsplit(device.endpoint).hostname
        if not usable_address(device.endpoint):
            return Result.GONE
        content = json.dumps(notification.__dict__).encode()
        try:
            res = self._http.post(
                device.endpoint,
                content=encrypt(content, device.p256dh, device.auth),
                headers={
                    "Authorization": sign(self._key, device.endpoint, self._contact, time.time()),
                    "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream",
                    "TTL": str(KEEP_SECONDS),
                    "Urgency": "high",
                },
            )
        except httpx.HTTPError as exc:
            log.warning("notification not sent", extra={"service": service, "reason": type(exc).__name__})
            return Result.FAILED
        if res.status_code in (404, 410):
            return Result.GONE
        if res.is_success:
            return Result.SENT
        log.warning("notification not sent", extra={"service": service, "status": res.status_code})
        return Result.FAILED


class MemoryPushSender:
    """Tests and local runs: keeps notifications instead of sending them."""

    def __init__(self, key: str | None = None) -> None:
        self._key = private_key(key or new_private_key())
        self.sent: list[tuple[Device, Notification]] = []
        self.answer = Result.SENT

    @property
    def public_key(self) -> str:
        return b64(_point(self._key.public_key()))

    def send(self, device: Device, notification: Notification) -> Result:
        if self.answer is Result.SENT:
            self.sent.append((device, notification))
        return self.answer
