"""What an event from Ring may look like, checked before anything acts on it.

The signature proves that Ring sent it. This makes sure that a change or a mistake on their side
can't put something endless or odd into addresses, file names or logs. Fields we don't use are ignored.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, Field, ValidationError

MAX_WEBHOOK_BYTES = 200_000  # a message on the queue holds at most 256 KB


def _text(value: Any) -> Any:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


# Printable, without spaces.
Id = Annotated[str, BeforeValidator(_text), Field(min_length=1, max_length=300, pattern=r"^[!-~]+$")]


class _Meta(BaseModel):
    account_id: Id | None = None
    request_id: Id | None = None
    time: str | None = Field(default=None, max_length=64)


class _Attributes(BaseModel):
    source: Id | None = None
    sub_type: Annotated[str, Field(max_length=100)] | None = None
    timestamp: Annotated[int, Field(ge=0, lt=10**14)] | Annotated[str, Field(max_length=64)] | None = None
    component_ids: Annotated[list[Id], Field(max_length=10)] | None = None


class _Data(BaseModel):
    type: Id
    attributes: Any = None  # checked for the events we act on


class _Envelope(BaseModel):
    meta: _Meta
    data: _Data


class BadEvent(ValueError):
    """The text says which fields are wrong, never what was in them."""


def check_event(payload: Any) -> None:
    try:
        event = _Envelope.model_validate(payload)
        acted_on = event.data.type in ("motion_detected", "device_removed", "app_integration_removed")
        attributes = _Attributes.model_validate(event.data.attributes or {}) if acted_on else _Attributes()
    except ValidationError as exc:
        raise BadEvent(", ".join(sorted({".".join(map(str, e["loc"][:3])) or "event" for e in exc.errors()}))) from None
    if event.data.type.startswith("clearpath."):
        raise BadEvent("one of our own messages")
    if event.data.type == "motion_detected" and not (event.meta.account_id and attributes.source):
        raise BadEvent("motion without an account or a device")
    if event.data.type == "app_integration_removed" and not event.meta.account_id:
        raise BadEvent("removal without an account")


def happened_at(payload: dict[str, Any]) -> int | None:
    """Epoch seconds. The earliest the event names, because one that Ring sends again may be newer than what it's about."""
    moments = []
    sent = (payload.get("meta") or {}).get("time")
    if isinstance(sent, str):
        try:  # 2026-01-31T12:00:00.123456789Z, with or without the fraction
            moment = datetime.fromisoformat(sent.partition(".")[0].removesuffix("Z").removesuffix("+00:00") + "+00:00")
            moments.append(int(moment.timestamp()))
        except ValueError:
            pass
    timestamp = ((payload.get("data") or {}).get("attributes") or {}).get("timestamp")
    if isinstance(timestamp, int) and timestamp > 10**12:
        moments.append(timestamp // 1000)
    return min(moments, default=None)
