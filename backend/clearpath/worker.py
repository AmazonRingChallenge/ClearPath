"""Background processing of Ring webhook events (runs from SQS)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from .capture import ImageCapture
from .store import Store

log = logging.getLogger(__name__)


# Motion events that come from sound, so there is nothing new to see.
NOT_CAMERA_MOTION = {"glass_break"}


def handle_event(
    payload: dict[str, Any],
    store: Store,
    capture: ImageCapture | None = None,
    *,
    last_attempt: bool = False,
    seconds_left: Callable[[], float] = lambda: float("inf"),
) -> None:
    meta = payload.get("meta") or {}
    data = payload.get("data") or {}
    event_type = data.get("type")
    attrs = data.get("attributes") or {}
    account_id = meta.get("account_id")
    device = attrs.get("source")

    if event_type == "app_integration_removed":
        # The resident removed ClearPath in the Ring app. Ring has already revoked
        # the tokens; delete everything stored for this account straight away.
        if account_id:
            store.delete_account(account_id)
            if capture and capture.images:
                capture.images.delete_account(account_id)
            log.info("integration removed; account data deleted", extra={"account_id": account_id})
        else:
            log.warning("app_integration_removed without an account id")
    elif event_type == "motion_detected":
        # A person walking by is a trigger for capturing an image, never a hazard
        # in itself. capture.py passes the image on to obstructions.py, which looks for
        # things that stay put.
        sub_type = attrs.get("sub_type")
        log.info("motion detected", extra={"account_id": account_id, "device": device, "sub_type": sub_type})
        if capture is None or not account_id or not device or sub_type in NOT_CAMERA_MOTION:
            return
        # Devices with several cameras say which ones saw motion; Ring returns one image per request.
        for component_id in attrs.get("component_ids") or [None]:
            capture.after_motion(
                account_id,
                device,
                attrs.get("timestamp"),
                component_id=component_id,
                last_attempt=last_attempt,
                seconds_left=seconds_left,
            )
    elif event_type in {
        "app_integration_added",
        "device_added",
        "device_removed",
        "device_online",
        "device_offline",
        "subscription_activated",
        "subscription_deactivated",
    }:
        log.info("event received", extra={"type": event_type, "account_id": account_id, "device": device})
    else:
        log.warning("unhandled event type", extra={"type": event_type})
