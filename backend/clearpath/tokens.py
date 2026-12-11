"""Getting a valid access token for a linked account.

Ring rotates refresh tokens: each refresh invalidates the old one. If two
requests refreshed with the same refresh token at once, one would fail and
look like a broken link. So refreshes take a short per-account lock, re-read
the record inside it, and save the new pair with a conditional write that
only succeeds if the stored refresh token is still the one used.
"""

from __future__ import annotations

import logging
import time

from .ring_client import RelinkRequired, RingAuth, RingClient
from .store import Store, TokenRecord

log = logging.getLogger(__name__)

REFRESH_BUFFER_SECONDS = 300
LOCK_LEASE_SECONDS = 10
LOCK_WAIT_SECONDS = 8
LOCK_POLL_SECONDS = 0.25


def _needs_refresh(record: TokenRecord, force: bool) -> bool:
    return force or record.expires_at - time.time() <= REFRESH_BUFFER_SECONDS


def get_valid_auth(store: Store, ring: RingClient, account_id: str, *, force_refresh: bool = False) -> RingAuth:
    record = store.get_linked(account_id)
    if record is None:
        raise RelinkRequired("no linked token for this account")
    if not _needs_refresh(record, force_refresh):
        return RingAuth.for_account(record.access_token, account_id)

    stale_access_token = record.access_token
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        owner = store.acquire_refresh_lock(account_id, LOCK_LEASE_SECONDS)
        if owner:
            try:
                current = store.get_linked(account_id)
                if current is None:
                    raise RelinkRequired("no linked token for this account")
                # Someone else refreshed while we waited for the lock.
                if current.access_token != stale_access_token and not _needs_refresh(current, False):
                    return RingAuth.for_account(current.access_token, account_id)

                fresh = ring.refresh(current.refresh_token, account_id)
                updated = TokenRecord(
                    account_id=account_id,
                    access_token=fresh.access_token,
                    refresh_token=fresh.refresh_token,
                    expires_at=fresh.expires_at,
                    updated_at=int(time.time()),
                    account_identifier=current.account_identifier,
                )
                if not store.replace_linked(updated, expected_refresh_token=current.refresh_token):
                    log.warning("refreshed token not saved: a newer pair was already stored")
                    latest = store.get_linked(account_id)
                    if latest is None:
                        raise RelinkRequired("no linked token for this account")
                    return RingAuth.for_account(latest.access_token, account_id)
                return RingAuth.for_account(updated.access_token, account_id)
            finally:
                store.release_refresh_lock(account_id, owner)

        time.sleep(LOCK_POLL_SECONDS)
        current = store.get_linked(account_id)
        if current is None:
            raise RelinkRequired("no linked token for this account")
        if current.access_token != stale_access_token and not _needs_refresh(current, False):
            return RingAuth.for_account(current.access_token, account_id)
        if time.monotonic() > deadline:
            raise TimeoutError("timed out waiting for another token refresh")
