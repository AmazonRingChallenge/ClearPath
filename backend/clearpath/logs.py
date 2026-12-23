"""Log setup for the Lambdas.

Lambda's plain-text logs print only the message and drop the `extra` fields, so
"event received" didn't say which event. This adds them to the end of the line.
Lambda's JSON log format already includes them, so it's left alone.
"""

from __future__ import annotations

import copy
import json
import logging
import os

_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "aws_request_id", "tenant_id"}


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
    if os.environ.get("AWS_LAMBDA_LOG_FORMAT", "").upper() == "JSON":
        return
    for handler in root.handlers:
        if not isinstance(handler.formatter, ExtraFieldsFormatter):
            handler.setFormatter(ExtraFieldsFormatter(handler.formatter or logging.Formatter()))
