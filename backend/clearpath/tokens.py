"""Getting a valid access token for a linked account.

Ring rotates refresh tokens: each refresh invalidates the old one. If two
requests refreshed with the same refresh token at once, one would fail and
look like a broken link. So refreshes take a short per-account lock, re-read
the record inside it, and save the new pair with a conditional write that
only succeeds if the stored refresh token is still the one used.

If Ring's answer is lost on the way, nobody can tell whether the old token still works. It isn't
tried again straight away: the next picture or the daily run does, and if Ring then refuses, the
resident has to connect ClearPath again. The same goes for a new pair that can't be saved.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TypeVar

from . import metrics
from .locks import REFRESH
from .ring_client import RelinkRequired, RingAuth, RingClient, RingError
from .store import Store, TokenRecord

log = logging.getLogger(__name__)

Answer = TypeVar("Answer")

REFRESH_BUFFER_SECONDS = 300
# Longer than one refresh can take (ring_client.REFRESH_SECONDS), with saving it.
LOCK_LEASE_SECONDS = 45
LOCK_WAIT_SECONDS = 8
LOCK_POLL_SECONDS = 0.25
SAVE_TRIES = 4
# Refresh tokens last ~30 days. Refreshing anything older than a day keeps a
# wide margin even if a few scheduled runs fail.
SCHEDULED_REFRESH_AGE_SECONDS = 24 * 60 * 60


def _needs_refresh(record: TokenRecord, force: bool) -> bool:
    return force or record.expires_at - time.time() <= REFRESH_BUFFER_SECONDS


def _save(store: Store, updated: TokenRecord, old_refresh_token: str) -> bool:
    """Ring only accepts the new pair from now on, so a moment of trouble must not lose it."""
    for tries in range(1, SAVE_TRIES + 1):
        try:
            if store.replace_linked(updated, expected_refresh_token=old_refresh_token):
                return True
            # An earlier try may have saved it, with only the answer lost.
            saved = store.get_linked(updated.account_id)
            return saved is not None and saved.refresh_token == updated.refresh_token
        except Exception:
            if tries == SAVE_TRIES:
                metrics.count("RefreshFailed")
                log.error("new tokens could not be saved: the resident may have to connect again")
                raise
            time.sleep(LOCK_POLL_SECONDS * 2**tries)
    raise AssertionError("unreachable")


def get_valid_auth(store: Store, ring: RingClient, account_id: str, *, force_refresh: bool = False) -> RingAuth:
    record = store.get_linked(account_id)
    if record is None:
        raise RelinkRequired("no linked token for this account")
    if not _needs_refresh(record, force_refresh):
        return RingAuth.for_account(record.access_token, account_id)

    stale_access_token = record.access_token
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        owner = store.acquire_lock(account_id, REFRESH, LOCK_LEASE_SECONDS)
        if owner:
            try:
                current = store.get_linked(account_id)
                if current is None:
                    raise RelinkRequired("no linked token for this account")
                # Someone else refreshed while we waited for the lock.
                if current.access_token != stale_access_token and not _needs_refresh(current, False):
                    return RingAuth.for_account(current.access_token, account_id)

                try:
                    fresh = ring.refresh(current.refresh_token, account_id)
                except RelinkRequired:
                    # So the pages can ask the resident to connect again. The next refresh that works takes it back.
                    store.note_refused(account_id, current.refresh_token)
                    raise
                updated = replace(
                    current,
                    access_token=fresh.access_token,
                    refresh_token=fresh.refresh_token,
                    expires_at=fresh.expires_at,
                    updated_at=int(time.time()),
                    refused_at=0,
                )
                if not _save(store, updated, current.refresh_token):
                    log.warning("refreshed token not saved: a newer pair was already stored")
                    latest = store.get_linked(account_id)
                    if latest is None:
                        raise RelinkRequired("no linked token for this account")
                    return RingAuth.for_account(latest.access_token, account_id)
                return RingAuth.for_account(updated.access_token, account_id)
            finally:
                store.release_lock(account_id, REFRESH, owner)

        time.sleep(LOCK_POLL_SECONDS)
        current = store.get_linked(account_id)
        if current is None:
            raise RelinkRequired("no linked token for this account")
        if current.access_token != stale_access_token and not _needs_refresh(current, False):
            return RingAuth.for_account(current.access_token, account_id)
        if time.monotonic() > deadline:
            raise TimeoutError("timed out waiting for another token refresh")


def ask_ring(store: Store, ring: RingClient, account_id: str, ask: Callable[[RingAuth], Answer]) -> Answer:
    """`ask` with a valid token. If Ring says the token stopped working early, once more with a new one."""
    try:
        return ask(get_valid_auth(store, ring, account_id))
    except RingError as exc:
        if exc.status != 401:
            raise
    return ask(get_valid_auth(store, ring, account_id, force_refresh=True))


def refresh_if_old(store: Store, ring: RingClient, account_id: str) -> bool:
    """The daily refresh of one account. Whether there was anything to do."""
    record = store.get_linked(account_id)
    if record is None or time.time() - record.updated_at < SCHEDULED_REFRESH_AGE_SECONDS:
        return False
    get_valid_auth(store, ring, account_id, force_refresh=True)
    return True
