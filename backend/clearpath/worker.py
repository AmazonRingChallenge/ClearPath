"""Background processing of Ring webhook events (runs from SQS)."""

from __future__ import annotations

import logging
from typing import Any

from .store import Store

log = logging.getLogger(__name__)


def handle_event(payload: dict[str, Any], store: Store) -> None:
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
            log.info("integration removed; account data deleted", extra={"account_id": account_id})
        else:
            log.warning("app_integration_removed without an account id")
    elif event_type == "motion_detected":
        # Next step: after motion, pull the latest image for each monitored route
        # and compare it with the approved reference image. A person walking by
        # is a trigger for capturing an image, never a hazard in itself.
        log.info(
            "motion detected",
            extra={"account_id": account_id, "device": device, "sub_type": attrs.get("sub_type")},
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
