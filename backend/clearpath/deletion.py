"""Deleting everything ClearPath stores for one account, and keeping proof that it was done.

There are two ways in: the resident asks on /account/delete, or removes ClearPath in the
Ring app. Ring requires that every copy goes, that the resident sees a confirmation, and
that we keep an audit log of the requests.

The order matters. The tokens go first: work already running for this account checks that
they're still there after it saves anything, and cleans up if they aren't. Then the
pictures, then the rest.

Someone can remove ClearPath and connect it again within seconds, while the removal is still on its
way to us. So a request only deletes what is older than itself: a connection made after it stays,
with what was saved since (forget_account).

A request made in ClearPath also leaves a message on the events queue before anything is
deleted. If the API is cut off part way, the worker finishes the job a minute later.
If it was finished, that message does nothing.

The audit entry never holds the account id, only a one-way hash of it, so it can show that
an account was deleted without keeping whose it was.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from collections.abc import Iterable
from dataclasses import asdict, replace

import httpx

from .events import EventQueue
from .images import ImageStore
from .jobs import FINISH_DELETION, job
from .ring_client import RelinkRequired, RingAuth, RingClient, RingError
from .store import Deletion, Store, TokenRecord

log = logging.getLogger(__name__)

# Longer than the API Lambda can run (29 seconds), so the two never overlap.
FINISH_DELAY_SECONDS = 60


def account_hash(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()


def forget_account(store: Store, images: ImageStore | None, account_id: str) -> None:
    """Delete everything but the tokens. If the account is connected, only what is older than that."""
    link = store.get_linked(account_id)
    if images and link:
        images.delete_account(account_id, before=link.installed_at)
    elif images:
        images.delete_account(account_id)
    store.delete_account(account_id)


def forget_if_gone(store: Store, images: ImageStore | None, account_id: str) -> bool:
    """Call this after saving anything: the resident may have removed ClearPath in the meantime."""
    if store.get_linked(account_id):
        return False
    forget_account(store, images, account_id)
    return True


def delete_everything(
    store: Store,
    images: ImageStore | None,
    account_id: str,
    *,
    reference: str,
    source: str,
    requested_at: int | None = None,
) -> TokenRecord | None:
    """Delete it all and record it. Returns the tokens the account had, which are no longer stored."""
    entry = store.get_deletion(reference)
    if entry is None:
        entry = Deletion(reference, account_hash(account_id), source, requested_at=requested_at or int(time.time()))
        store.put_deletion(entry)
    elif entry.completed_at:
        return None  # a repeat of a finished request; the resident may have connected again since
    tokens = store.unlink(account_id, before=entry.requested_at)
    forget_account(store, images, account_id)
    done = replace(entry, completed_at=int(time.time()))
    if images:
        images.put_deletion_record(reference, asdict(done))
    store.put_deletion(done)
    log.info("account deleted", extra={"reference": reference, "source": entry.source})
    return tokens


def delete_on_request(
    store: Store, images: ImageStore | None, queue: EventQueue, ring: RingClient, account_id: str
) -> str:
    """The resident asked in ClearPath. Returns the reference for their confirmation.

    Raises only if nothing has been deleted yet, so the resident can try again.
    """
    reference = f"CP-{secrets.token_hex(6).upper()}"
    store.put_deletion(Deletion(reference, account_hash(account_id), "clearpath", int(time.time())))
    queue.send(
        job(FINISH_DELETION, account_id, reference=reference),
        delay_seconds=FINISH_DELAY_SECONDS,
    )
    try:
        tokens = delete_everything(store, images, account_id, reference=reference, source="clearpath")
    except Exception:
        log.exception("deletion not finished; the worker will finish it", extra={"reference": reference})
        return reference
    if tokens and tokens.refresh_token:
        _pause_at_ring(ring, tokens, reference)
    return reference


def delete_after_removal(
    store: Store, images: ImageStore | None, account_id: str, request_id: str | None, removed_at: int | None = None
) -> None:
    """The resident removed ClearPath in the Ring app, and Ring told us."""
    # The same event always gets the same reference, so a retry doesn't add another audit entry.
    code = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:12] if request_id else secrets.token_hex(6)
    # Never later than now, or it could take a newer connection with it.
    asked = min(removed_at or int(time.time()), int(time.time()))
    delete_everything(store, images, account_id, reference=f"RING-{code.upper()}", source="ring", requested_at=asked)


def delete_again(store: Store, images: ImageStore, account_ids: Iterable[str], *, really: bool = True) -> list[str]:
    """After the table was restored from a backup: delete whoever had been deleted since. The references.

    The records in the bucket say who, by hash.
    """
    asked: dict[str, dict] = {}
    for record in images.deletion_records():
        known = asked.get(record["account_hash"])
        if known is None or known["requested_at"] < record["requested_at"]:
            asked[record["account_hash"]] = record
    found = []
    for account_id in account_ids:
        record = asked.get(account_hash(account_id))
        if record is None:
            continue
        link = store.get_linked(account_id)
        if link and link.installed_at > record["requested_at"]:
            continue  # connected again after that deletion, and still is
        found.append(record["reference"])
        if really:
            store.unlink(account_id, before=record["requested_at"])
            forget_account(store, images, account_id)
    return found


def _pause_at_ring(ring: RingClient, tokens: TokenRecord, reference: str) -> None:
    """Ask Ring to stop sending this account's events.

    Only the resident can remove ClearPath at Ring: with one-way account linking, Ring answers
    403 if an app tries. Until they do, a pause keeps new events from being sent. Without the
    tokens nothing could be fetched anyway, so a failure here changes nothing for the resident.
    """
    try:
        access_token = tokens.access_token
        if tokens.expires_at - time.time() < 60:
            access_token = ring.refresh(tokens.refresh_token, tokens.account_id).access_token
        ring.pause_app_integration(RingAuth.for_account(access_token, tokens.account_id))
    except (RingError, RelinkRequired, httpx.HTTPError) as exc:
        log.warning("Ring not paused after deletion", extra={"reference": reference, "reason": type(exc).__name__})
