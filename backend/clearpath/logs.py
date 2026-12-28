"""Log setup for the Lambdas.

Lambda's plain-text logs print only the message and drop the `extra` fields, so
"event received" didn't say which event. This adds them to the end of the line.
Lambda's JSON log format already includes them, so it's left alone.

Our own messages never hold an address, a key or a picture's link. But an error from a library can
quote the request it was about, so `Redacted` goes over everything that is logged, in either format.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import traceback

_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "aws_request_id", "tenant_id"}


_PRIVATE = (
    (re.compile(r"[\w.%+'-]+@[\w-]+(\.[\w-]+)+"), "[address]"),
    # What comes after the ? in a link, such as the keys of a picture's link. The # too: invitations use it.
    (re.compile(r"(https?://[^\s?#'\"<>]+)[?#][^\s'\"<>]*"), r"\1?[removed]"),
    (re.compile(r"(?i)\b(bearer|basic|vapid)\s+[\w.~+/=,-]{8,}"), r"\1 [removed]"),
    # name=value and "name": "value"
    (
        re.compile(
            r"(?i)([\w-]*(?:token|secret|password|authorization|cookie|signature|nonce|api_key)[\w-]*['\"]?\s*[=:]\s*['\"]?)"
            r"[^\s'\"&,;)}\]]{6,}"
        ),
        r"\1[removed]",
    ),
    (re.compile(r"\beyJ[\w-]+\.[\w.-]+"), "[removed]"),
)


def redact(text: str) -> str:
    for pattern, instead in _PRIVATE:
        text = pattern.sub(instead, text)
    return text


class Redacted(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = redact(record.getMessage()), None
        for name, value in vars(record).items():
            if name not in _STANDARD and isinstance(value, str):
                setattr(record, name, redact(value))
        if record.exc_info:
            kind, exc, trace = record.exc_info if isinstance(record.exc_info, tuple) else (None, None, None)
            if exc is not None:
                text = redact("".join(traceback.format_exception(kind, exc, trace)).rstrip())
                # Lambda's JSON format reads exc_info itself, so it must not find the original.
                record.exc_info, record.exc_text = None, None
                record.msg = f"{record.msg}\n{text}"
        return True


class ExtraFieldsFormatter(logging.Formatter):
    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        extra = {k: v for k, v in vars(record).items() if k not in _STANDARD and not k.startswith("_")}
        if extra:
            record = copy.copy(record)
            record.msg = f"{record.getMessage()} {json.dumps(extra, default=str)}"
            record.args = None
        return self.inner.format(record)


def setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
    # httpx logs every URL at INFO, and Ring's image URLs carry credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for handler in root.handlers:
        if not any(isinstance(f, Redacted) for f in handler.filters):
            handler.addFilter(Redacted())
    if os.environ.get("AWS_LAMBDA_LOG_FORMAT", "").upper() == "JSON":
        return
    for handler in root.handlers:
        if not isinstance(handler.formatter, ExtraFieldsFormatter):
            handler.setFormatter(ExtraFieldsFormatter(handler.formatter or logging.Formatter()))
