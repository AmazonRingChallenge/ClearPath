"""Handing verified webhook events to the background worker.

Ring needs a 2xx within 5 seconds, and on Lambda nothing reliably runs after
the response is sent. So the webhook route only verifies, de-duplicates and
enqueues; the worker Lambda (worker.py) does the actual processing from SQS.
"""

from __future__ import annotations

import json
from typing import Any, Protocol


class EventQueue(Protocol):
    def send(self, event: dict[str, Any], delay_seconds: int = 0) -> None: ...


class SqsEventQueue:
    def __init__(self, queue_url: str, client=None) -> None:
        if client is None:
            import boto3

            client = boto3.client("sqs")
        self.client = client
        self.queue_url = queue_url

    def send(self, event: dict[str, Any], delay_seconds: int = 0) -> None:
        self.client.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps(event), DelaySeconds=delay_seconds)


class MemoryEventQueue:
    """Local runs and tests: keeps events in a list."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def send(self, event: dict[str, Any], delay_seconds: int = 0) -> None:
        self.events.append(event)
