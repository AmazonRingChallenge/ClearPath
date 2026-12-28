"""One at a time, across all the Lambdas that may be running.

    with held(store, account_id, EDIT, seconds=30, wait=5):
        ...

A lock is a lease: if its holder is cut off, it opens by itself after `seconds`. So hold it only for
work that ends well within that time.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from .store import Store

REFRESH = "REFRESH_LOCK"
EDIT = "EDIT_LOCK"  # changes to routes, cameras and family
NEW_VIEW = "VIEW_LOCK"  # looking for a route in a new picture, which takes a lot of computing
POLL_SECONDS = 0.25


def sending_to(person: str) -> str:
    """The lock for messages to one person, so that they get at most what they chose."""
    return f"SEND_LOCK#{person}"


class Busy(Exception):
    """Someone else held it for too long."""


@contextmanager
def held(store: Store, account_id: str, name: str, *, seconds: int, wait: float = 0) -> Iterator[None]:
    deadline = time.monotonic() + wait
    while (owner := store.acquire_lock(account_id, name, seconds)) is None:
        if time.monotonic() >= deadline:
            raise Busy(name)
        time.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        store.release_lock(account_id, name, owner)
