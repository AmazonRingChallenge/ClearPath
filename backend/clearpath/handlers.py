"""AWS Lambda entry points.

  api_handler      API Gateway (HTTP API) -> FastAPI via Mangum
  worker_handler   SQS -> webhook events and our own messages (partial batch failures)
                   EventBridge schedule, with REMINDERS_EVENT as its input -> reminders.py
  refresh_handler  EventBridge schedule -> refresh every linked account's tokens,
                   so a resident who doesn't open the app for 30 days stays linked

The schedules only put one message for each home on the queue (jobs.py), and the worker does the rest.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from functools import lru_cache, partial

from . import metrics
from .capture import ImageCapture, ImageNotReady
from .config import load_ring_credentials, load_settings, missing_settings
from .emails import EmailSender, make_email_sender
from .events import SqsEventQueue
from .images import S3ImageStore
from .jobs import FAN_OUT, FINISH_DELETION, REFRESH, REMINDERS, job
from .logs import setup_logging
from .push import PushSender, WebPushSender, new_private_key
from .reminders import Reminders
from .ring_client import RelinkRequired, RingClient
from .store import DynamoStore
from .tokens import refresh_if_old
from .worker import handle_event

setup_logging()
log = logging.getLogger(__name__)

# A motion event without an image isn't a failure, so stop looking after a few tries.
MAX_IMAGE_TRIES = 4
IMAGE_RETRY_SECONDS = 180
# Don't start on another message with less time than this left. Fetching one picture can take that long.
MIN_SECONDS_PER_MESSAGE = 45
# What has to happen first when several messages arrive together.
FIRST = (FINISH_DELETION, "app_integration_removed")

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
def _queue() -> SqsEventQueue | None:
    url = load_settings().events_queue_url
    return SqsEventQueue(url) if url else None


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
    from .ai_check import bedrock_checker, usable_model
    from .naming import object_namer
    from .obstructions import ObstructionFinder

    model = load_settings().ai_model
    if model and not usable_model(model):
        log.error("CLEARPATH_AI_MODEL is ignored: it must start with us.")
    checker = partial(bedrock_checker, model) if usable_model(model) else None
    return ImageCapture(
        _store(),
        _ring(),
        images,
        finder=ObstructionFinder(_store(), images, object_namer, checker),
        alerts=_reminders(),
        queue=_queue(),
    )


@lru_cache(maxsize=1)
def _api():
    from mangum import Mangum

    from .app import Deps, create_app
    from .legal import Legal

    settings = load_settings()
    if not settings.events_queue_url:
        raise RuntimeError("CLEARPATH_EVENTS_QUEUE_URL is not set")
    if missing := missing_settings(settings):
        # Production must not go live half set up. Elsewhere, only what needs them is missing.
        if settings.stage == "prod":
            raise RuntimeError(f"not set: {', '.join(missing)}")
        log.warning("some settings are missing", extra={"missing": missing})
    deps = Deps(
        store=_store(),
        queue=_queue(),
        ring=_ring(),
        creds=load_ring_credentials(),
        images=_images(),
        emails=_emails(),
        base_url=settings.base_url,
        push=_push(),
        legal=Legal(settings.operator, settings.support_email, settings.policy_date),
        ai=(settings.ai_model or "").startswith("us."),  # the same test as in ai_check.py, without loading Pillow
    )
    return Mangum(create_app(deps), lifespan="off")


def api_handler(event, context):
    return _api()(event, context)


def worker_handler(event, context):
    def seconds_left() -> float:
        return context.get_remaining_time_in_millis() / 1000

    if event == REMINDERS_EVENT:
        metrics.count("RemindersRun")
        reminders = _reminders()
        if reminders is None:
            log.warning("no reminders: CLEARPATH_BASE_URL is not set")
            return {"homes": 0}
        try:
            _look_for_trouble()
        except Exception:
            log.exception("could not look for unfinished deletions")
        if _queue() is None:
            return {"homes": reminders.run(seconds_left)}
        return {"homes": _fan_out(REMINDERS, seconds_left, due=int(time.time()))}

    failures, waiting = [], []
    for record in event.get("Records", []):
        try:
            waiting.append((record, json.loads(record["body"])))
        except ValueError:
            metrics.count("EventsFailed")
            log.error("event dropped: it can't be read", extra={"message_id": record.get("messageId")})
    waiting.sort(key=lambda pair: _type(pair[1]) not in FIRST)
    for number, (record, payload) in enumerate(waiting):
        try:
            if number and seconds_left() < MIN_SECONDS_PER_MESSAGE:
                _send_back(payload)
                continue
            deliveries = int((record.get("attributes") or {}).get("ApproximateReceiveCount", 1))
            _handle(payload, deliveries, seconds_left)
        except ImageNotReady:
            # Expected and already logged: SQS delivers the event again after the visibility timeout.
            failures.append({"itemIdentifier": record["messageId"]})
        except Exception:
            metrics.count("EventsFailed")
            log.exception("event processing failed", extra={"message_id": record.get("messageId")})
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}


def _type(payload) -> str | None:
    data = payload.get("data") if isinstance(payload, dict) else None
    return data.get("type") if isinstance(data, dict) else None


def _handle(payload, deliveries: int, seconds_left: Callable[[], float]) -> None:
    if _type(payload) == FAN_OUT:
        about = payload["data"]["attributes"]
        _fan_out(about["kind"], seconds_left, about["cursor"], **about["about"])
        return
    meta = payload.get("meta") if isinstance(payload, dict) else None
    tried = meta.get("clearpath_tries", 0) if isinstance(meta, dict) else 0
    tries = deliveries + (tried if isinstance(tried, int) else 0)
    try:
        handle_event(
            payload,
            _store(),
            _capture(),
            last_attempt=tries >= MAX_IMAGE_TRIES,
            seconds_left=seconds_left,
            reminders=_reminders(),
            ring=_ring(),
        )
    except ImageNotReady:
        # A new message with a short wait. The queue's own retry waits for as long as a run may take.
        payload["meta"]["clearpath_tries"] = tries
        _send_back(payload, IMAGE_RETRY_SECONDS)


def _send_back(payload, delay_seconds: int = 0) -> None:
    queue = _queue()
    if queue is None:
        raise ImageNotReady("no queue to put it back on")
    queue.send(payload, delay_seconds=delay_seconds)


def _fan_out(kind: str, seconds_left: Callable[[], float], cursor: str | None = None, **about) -> int:
    """One message for each home. How many. If time runs out, another message goes on from there."""
    store, queue, sent = _store(), _queue(), 0
    while True:
        accounts, cursor = store.linked_page(cursor)
        for account_id in accounts:
            queue.send(job(kind, account_id, **about))
        sent += len(accounts)
        if cursor is None:
            return sent
        if seconds_left() < MIN_SECONDS_PER_MESSAGE:
            queue.send(job(FAN_OUT, kind=kind, cursor=cursor, about=about))
            return sent


def _look_for_trouble() -> None:
    """Deletions that should have finished long ago. An alarm watches the number."""
    late = [d for d in _store().open_deletions() if time.time() - d.requested_at > 3600]
    metrics.count("DeletionsOverdue", len(late))
    for entry in late:
        log.error("a deletion has not finished after an hour", extra={"reference": entry.reference})


def refresh_handler(event, context):
    if _queue():
        result = {"queued": _fan_out(REFRESH, lambda: context.get_remaining_time_in_millis() / 1000)}
        log.info("scheduled refresh started", extra=result)
        return result
    store, ring = _store(), _ring()
    refreshed = relink = failed = 0
    for record in store.list_linked():
        try:
            refreshed += refresh_if_old(store, ring, record.account_id)
        except RelinkRequired:
            relink += 1
            log.warning("account needs relinking", extra={"account_id": record.account_id})
        except Exception:
            failed += 1
            log.exception("scheduled refresh failed", extra={"account_id": record.account_id})
    metrics.count("RefreshFailed", failed)
    result = {"refreshed": refreshed, "relink_required": relink, "failed": failed}
    log.info("scheduled refresh done", extra=result)
    return result
