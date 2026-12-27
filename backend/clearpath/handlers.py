"""AWS Lambda entry points.

  api_handler      API Gateway (HTTP API) -> FastAPI via Mangum
  worker_handler   SQS -> webhook event processing (partial batch failures)
                   EventBridge schedule, with REMINDERS_EVENT as its input -> reminders.py
  refresh_handler  EventBridge schedule -> refresh every linked account's tokens,
                   so a resident who doesn't open the app for 30 days stays linked
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache

from .capture import ImageCapture, ImageNotReady
from .config import load_ring_credentials, load_settings
from .emails import EmailSender, make_email_sender
from .events import SqsEventQueue
from .images import S3ImageStore
from .logs import setup_logging
from .push import PushSender, WebPushSender, new_private_key
from .reminders import Reminders
from .ring_client import RelinkRequired, RingClient
from .store import DynamoStore
from .tokens import get_valid_auth
from .worker import handle_event

setup_logging()
log = logging.getLogger(__name__)

# Refresh tokens last ~30 days. Refreshing anything older than a day keeps a
# wide margin even if a few scheduled runs fail.
SCHEDULED_REFRESH_AGE_SECONDS = 24 * 60 * 60

# The queue moves an event to the dead-letter queue after 5 deliveries. Stop
# looking for an image before that: a motion event without one isn't a failure.
MAX_IMAGE_DELIVERIES = 4

# What the schedule that runs every 15 minutes sends. infra/ and the README use the same.
REMINDERS_EVENT = {"clearpath": "reminders"}


@lru_cache(maxsize=1)
def _store() -> DynamoStore:
    settings = load_settings()
    if not settings.table_name:
        raise RuntimeError("CLEARPATH_TABLE is not set")
    return DynamoStore(settings.table_name)


@lru_cache(maxsize=1)
def _ring() -> RingClient:
    creds = load_ring_credentials()
    return RingClient(creds.client_id, creds.client_secret, load_settings().user_agent)


@lru_cache(maxsize=1)
def _images() -> S3ImageStore | None:
    bucket = load_settings().images_bucket
    return S3ImageStore(bucket) if bucket else None


@lru_cache(maxsize=1)
def _emails() -> EmailSender | None:
    return make_email_sender(load_settings())


@lru_cache(maxsize=1)
def _push() -> PushSender | None:
    base_url = load_settings().base_url
    return WebPushSender(_store().push_key(new_private_key), contact=base_url) if base_url else None


@lru_cache(maxsize=1)
def _reminders() -> Reminders | None:
    base_url = load_settings().base_url
    return Reminders(_store(), _emails(), _push(), base_url) if base_url else None


@lru_cache(maxsize=1)
def _capture() -> ImageCapture:
    images = _images()
    if images is None:
        return ImageCapture(_store(), _ring(), None)
    # Imported here because numpy is slow to load and only the worker needs it.
    from .naming import object_namer
    from .obstructions import ObstructionFinder

    return ImageCapture(
        _store(),
        _ring(),
        images,
        finder=ObstructionFinder(_store(), images, object_namer),
        alerts=_reminders(),
    )


@lru_cache(maxsize=1)
def _api():
    from mangum import Mangum

    from .app import Deps, create_app

    settings = load_settings()
    if not settings.events_queue_url:
        raise RuntimeError("CLEARPATH_EVENTS_QUEUE_URL is not set")
    deps = Deps(
        store=_store(),
        queue=SqsEventQueue(settings.events_queue_url),
        ring=_ring(),
        creds=load_ring_credentials(),
        images=_images(),
        emails=_emails(),
        base_url=settings.base_url,
        push=_push(),
    )
    return Mangum(create_app(deps), lifespan="off")


def api_handler(event, context):
    return _api()(event, context)


def worker_handler(event, context):
    if event == REMINDERS_EVENT:
        reminders = _reminders()
        if reminders is None:
            log.warning("no reminders: CLEARPATH_BASE_URL is not set")
            return {"homes": 0}
        return {"homes": reminders.run(lambda: context.get_remaining_time_in_millis() / 1000)}
    failures = []
    for record in event.get("Records", []):
        try:
            deliveries = int((record.get("attributes") or {}).get("ApproximateReceiveCount", 1))
            handle_event(
                json.loads(record["body"]),
                _store(),
                _capture(),
                last_attempt=deliveries >= MAX_IMAGE_DELIVERIES,
                seconds_left=lambda: context.get_remaining_time_in_millis() / 1000,
            )
        except ImageNotReady:
            # Expected and already logged: SQS delivers the event again after the visibility timeout.
            failures.append({"itemIdentifier": record["messageId"]})
        except Exception:
            log.exception("event processing failed", extra={"message_id": record.get("messageId")})
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}


def refresh_handler(event, context):
    import time

    store, ring = _store(), _ring()
    refreshed = relink = failed = 0
    for record in store.list_linked():
        if time.time() - record.updated_at < SCHEDULED_REFRESH_AGE_SECONDS:
            continue
        try:
            get_valid_auth(store, ring, record.account_id, force_refresh=True)
            refreshed += 1
        except RelinkRequired:
            relink += 1
            log.warning("account needs relinking", extra={"account_id": record.account_id})
        except Exception:
            failed += 1
            log.exception("scheduled refresh failed", extra={"account_id": record.account_id})
    result = {"refreshed": refreshed, "relink_required": relink, "failed": failed}
    log.info("scheduled refresh done", extra=result)
    return result
