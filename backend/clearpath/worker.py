"""Background processing of Ring webhook events, and of our own messages in jobs.py (runs from SQS).

A message can arrive twice, late, or in another order than it was sent. So everything here can be done
again without harm, and says when it's no longer wanted.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import metrics
from .cameras import device_of
from .capture import ImageCapture, ImageNotReady
from .deletion import delete_after_removal, delete_everything
from .envelope import BadEvent, check_event, happened_at
from .images import camera_id
from .jobs import CHECK_PICTURE, FINISH_DELETION, REFRESH, REMINDERS
from .locks import EDIT, held
from .places import Places, forget_camera
from .ring_client import RelinkRequired, RingClient
from .store import Store
from .tokens import ask_ring, refresh_if_old

if TYPE_CHECKING:
    from .images import ImageStore
    from .reminders import Reminders

log = logging.getLogger(__name__)

# The timer runs every 15 minutes, so by then the next message is there.
REMINDERS_LATE_SECONDS = 14 * 60


# Motion events that come from sound, so there is nothing new to see.
NOT_CAMERA_MOTION = {"glass_break"}


def handle_event(
    payload: dict[str, Any],
    store: Store,
    capture: ImageCapture | None = None,
    *,
    last_attempt: bool = False,
    seconds_left: Callable[[], float] = lambda: float("inf"),
    reminders: Reminders | None = None,
    ring: RingClient | None = None,
) -> None:
    kind = (payload.get("data") or {}).get("type") if isinstance(payload, dict) else None
    if kind in (FINISH_DELETION, CHECK_PICTURE, REMINDERS, REFRESH):  # Ring's types never look like ours
        _own_job(payload, store, capture, reminders, ring, seconds_left)
        return
    try:
        check_event(payload)
    except BadEvent as exc:
        # Trying again would change nothing.
        metrics.count("EventsFailed")
        log.error("event dropped: it isn't as expected", extra={"reason": str(exc)})
        return
    meta = payload.get("meta") or {}
    data = payload.get("data") or {}
    event_type = data.get("type")
    attrs = data.get("attributes") or {}
    account_id = meta.get("account_id")
    device = attrs.get("source")

    images = capture.images if capture else None

    if event_type == "app_integration_removed":
        # The resident removed ClearPath in the Ring app. Ring has already revoked
        # the tokens; delete everything stored for this account straight away.
        delete_after_removal(store, images, account_id, meta.get("request_id"), happened_at(payload))
    elif event_type == "motion_detected":
        # A person walking by is a trigger for capturing an image, never a hazard
        # in itself. capture.py passes the image on to obstructions.py, which looks for
        # things that stay put.
        sub_type = attrs.get("sub_type")
        log.info("motion detected", extra={"account_id": account_id, "device": device, "sub_type": sub_type})
        if capture is None or not account_id or not device or sub_type in NOT_CAMERA_MOTION:
            return
        # Devices with several cameras say which ones saw motion; Ring returns one image per request.
        waiting: list[str | None] = []
        for component_id in dict.fromkeys(attrs.get("component_ids") or [None]):
            try:
                capture.after_motion(
                    account_id,
                    device,
                    attrs.get("timestamp"),
                    component_id=component_id,
                    last_attempt=last_attempt,
                    seconds_left=seconds_left,
                )
            except ImageNotReady:
                waiting.append(component_id)
        if waiting:
            if waiting != [None]:
                attrs["component_ids"] = waiting  # the others are done
            raise ImageNotReady("no image yet")
    elif event_type == "device_removed":
        if ring and capture and capture.images and account_id and device:
            _forget_if_removed(store, capture.images, ring, account_id, device)
    elif event_type in {
        # Nothing to keep: the pages ask Ring for the cameras, and whether they are online, when they show them.
        "app_integration_added",
        "device_added",
        "device_online",
        "device_offline",
        "subscription_activated",
        "subscription_deactivated",
    }:
        log.info("event received", extra={"type": event_type, "account_id": account_id, "device": device})
    else:
        log.warning("unhandled event type", extra={"type": event_type})


def _forget_if_removed(store: Store, images: ImageStore, ring: RingClient, account_id: str, device: str) -> None:
    """ClearPath may no longer use this device, so nothing about it stays. Ring sends this event once for
    each permission that covered it, and late ones after it was added again, so Ring's list decides."""
    ids = {"account_id": account_id, "device": device}
    if store.get_linked(account_id) is None:
        return
    try:
        devices = ask_ring(store, ring, account_id, ring.list_devices)
    except RelinkRequired:
        log.warning("removed device not confirmed: the account needs relinking", extra=ids)
        return
    if any(str(d["id"]) == device for d in devices):
        log.info("device kept: Ring still lists it", extra=ids)
        return
    with held(store, account_id, EDIT, seconds=60, wait=10):
        places = Places(store, account_id, {camera for camera, _ in images.list_pictures(account_id)})
        for camera in [c for c in places.cameras if device_of(c) == camera_id(device)]:
            # First, so that a picture on its way is dropped (capture.py).
            store.remove_camera(account_id, camera)
            forget_camera(store, images, places, camera)
    log.info("device removed: its routes and pictures are deleted", extra=ids)


def _own_job(
    payload: dict[str, Any],
    store: Store,
    capture: ImageCapture | None,
    reminders: Reminders | None,
    ring: RingClient | None,
    seconds_left: Callable[[], float],
) -> None:
    kind, attrs, account_id = payload["data"]["type"], payload["data"]["attributes"], payload["meta"]["account_id"]
    if kind == FINISH_DELETION:
        # Sent with every request made in ClearPath, in case the API was cut off part way.
        images = capture.images if capture else None
        delete_everything(store, images, account_id, reference=attrs["reference"], source="clearpath")
    elif kind == CHECK_PICTURE:
        if capture:
            capture.check_again(account_id, attrs["camera"], attrs["taken_ms"], seconds_left)
    elif kind == REMINDERS:
        if reminders is None:
            return
        if time.time() - attrs["due"] > REMINDERS_LATE_SECONDS:
            log.info("reminders skipped: the next run has them", extra={"account_id": account_id})
            return
        reminders.for_home(account_id)
    elif kind == REFRESH and ring:
        try:
            refresh_if_old(store, ring, account_id)
        except RelinkRequired:
            metrics.count("RelinkNeeded")
            log.warning("account needs relinking", extra={"account_id": account_id})
        except Exception:
            metrics.count("RefreshFailed")
            raise
