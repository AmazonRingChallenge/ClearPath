"""Deleting everything ClearPath stores for one account, and keeping proof that it was done.

There are two ways in: the resident asks on /account/delete, or removes ClearPath in the
Ring app. Ring requires that every copy goes, that the resident sees a confirmation, and
that we keep an audit log of the requests.

The order matters. The tokens go first: work already running for this account checks that
they're still there after it saves anything, and cleans up if they aren't. Then the
pictures, then the rest.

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
from dataclasses import replace

import httpx

from .events import EventQueue
from .images import ImageStore
from .ring_client import RelinkRequired, RingAuth, RingClient, RingError
from .store import Deletion, Store, TokenRecord

log = logging.getLogger(__name__)

# Our own message on the events queue. Ring's event types never contain a dot.
FINISH_EVENT = "clearpath.finish_deletion"
# Longer than the API Lambda can run (29 seconds), so the two never overlap.
FINISH_DELAY_SECONDS = 60


def account_hash(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()


def delete_everything(
    store: Store, images: ImageStore | None, account_id: str, *, reference: str, source: str
) -> TokenRecord | None:
    """Delete it all and record it. Returns the tokens the account had, which are no longer stored."""
    entry = store.get_deletion(reference)
    if entry is None:
        entry = Deletion(reference, account_hash(account_id), source, requested_at=int(time.time()))
        store.put_deletion(entry)
    elif entry.completed_at:
        return None  # a repeat of a finished request; the resident may have connected again since
    tokens = store.unlink(account_id)
    if images:
        images.delete_account(account_id)
    store.delete_account(account_id)
    store.put_deletion(replace(entry, completed_at=int(time.time())))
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
        {"meta": {"account_id": account_id}, "data": {"type": FINISH_EVENT, "attributes": {"reference": reference}}},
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


def delete_after_removal(store: Store, images: ImageStore | None, account_id: str, request_id: str | None) -> None:
    """The resident removed ClearPath in the Ring app, and Ring told us."""
    # The same event always gets the same reference, so a retry doesn't add another audit entry.
    code = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:12] if request_id else secrets.token_hex(6)
    delete_everything(store, images, account_id, reference=f"RING-{code.upper()}", source="ring")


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
