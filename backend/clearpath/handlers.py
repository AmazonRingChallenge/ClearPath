"""AWS Lambda entry points.

  api_handler      API Gateway (HTTP API) -> FastAPI via Mangum
  worker_handler   SQS -> webhook event processing (partial batch failures)
  refresh_handler  EventBridge schedule -> refresh every linked account's tokens,
                   so a resident who doesn't open the app for 30 days stays linked
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache

from .config import load_ring_credentials, load_settings
from .events import SqsEventQueue
from .ring_client import RelinkRequired, RingClient
from .store import DynamoStore
from .tokens import get_valid_auth
from .worker import handle_event

logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger(__name__)

# Refresh tokens last ~30 days. Refreshing anything older than a day keeps a
# wide margin even if a few scheduled runs fail.
SCHEDULED_REFRESH_AGE_SECONDS = 24 * 60 * 60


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
    )
    return Mangum(create_app(deps), lifespan="off")


def api_handler(event, context):
    return _api()(event, context)


def worker_handler(event, context):
    failures = []
    for record in event.get("Records", []):
        try:
            handle_event(json.loads(record["body"]), _store())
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
