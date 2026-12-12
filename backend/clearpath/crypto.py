"""HMAC helpers for Ring account linking and webhooks.

Both use the app's HMAC signing key with HMAC-SHA256, but encode differently:
  - Linking nonce: URL-safe Base64 without padding of HMAC("<time_ms>:<account_id>")
  - Webhook:       "sha256=" + lowercase hex of HMAC(raw body bytes), in X-Signature
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid

# Fixed namespace for ClearPath's Hardware_Id UUIDs. Changing it changes every
# Hardware_Id the app sends, so leave it alone once deployed.
HARDWARE_ID_NAMESPACE = uuid.UUID("3d0c8f4e-6a2b-4c1e-9b7d-2f5a8e1c0b94")

# Ring's link `time` is epoch milliseconds; accept it for at most 10 minutes.
LINK_MAX_AGE_SECONDS = 600


def compute_nonce(time_ms: int | str, account_id: str, signing_key: str) -> str:
    digest = hmac.new(
        signing_key.encode("utf-8"), f"{time_ms}:{account_id}".encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def nonce_matches(nonce: str, time_ms: int | str, account_id: str, signing_key: str) -> bool:
    expected = compute_nonce(time_ms, account_id, signing_key)
    return hmac.compare_digest(expected.encode("utf-8"), nonce.encode("utf-8"))


def is_fresh_link_time(time_ms: str | int, now: float | None = None) -> bool:
    try:
        sent = int(time_ms) / 1000
    except (TypeError, ValueError):
        return False
    age = (now if now is not None else time.time()) - sent
    return 0 <= age <= LINK_MAX_AGE_SECONDS


def compute_webhook_signature(raw_body: bytes, signing_key: str) -> str:
    digest = hmac.new(signing_key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(raw_body: bytes, received: str | None, signing_key: str) -> bool:
    if not received:
        return False
    expected = compute_webhook_signature(raw_body, signing_key)
    return hmac.compare_digest(expected.encode("utf-8"), received.strip().encode("utf-8"))


def hardware_id_for(name: str) -> str:
    """Stable UUID used as Ring's Hardware_Id header (never random per request)."""
    return str(uuid.uuid5(HARDWARE_ID_NAMESPACE, name))


def account_hardware_id(account_id: str) -> str:
    return hardware_id_for(f"account:{account_id}")


def app_hardware_id(client_id: str) -> str:
    return hardware_id_for(f"app:{client_id}")


def mask_email(email: str | None) -> str:
    """'jane@example.com' -> 'j***e@example.com'. Ring shows this to the resident."""
    if not email or "@" not in email:
        return "ClearPath account"
    local, domain = email.rsplit("@", 1)
    if not local:
        return f"***@{domain}"
    masked = f"{local[0]}***" if len(local) <= 2 else f"{local[0]}***{local[-1]}"
    return f"{masked}@{domain}"
