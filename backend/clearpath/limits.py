"""How much one account can use, and how often anyone can ask.

Everyone has the same limits today. They are only there to keep one picture's checks inside
one worker run. When there are plans, decide here from the account which limits apply:
walking_routes.py asks for them each time a route is added, and the page hides what is full.
A lower limit never removes routes that are already there.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse

from .store import Store, TokenRecord


@dataclass(frozen=True)
class Limits:
    routes: int  # over all cameras
    routes_per_camera: int  # each one is compared with every new picture from the camera


def limits_for(account: TokenRecord) -> Limits:
    return Limits(routes=20, routes_per_camera=5)


# ── How often something may be asked for ───────────────────────────────────


@dataclass(frozen=True)
class Rate:
    name: str
    times: int
    seconds: int


MINUTES = 60
# For each network address, on what can be reached without a sign-in. Several people can share one.
LINK = Rate("link", 30, 10 * MINUTES)
SIGN_IN = Rate("sign-in", 30, 10 * MINUTES)
JOIN = Rate("join", 60, 10 * MINUTES)
# For everyone together. Ring calls this once for each new connection.
TOKEN_EXCHANGE = Rate("token-exchange", 600, 10 * MINUTES)
# For each account. Each one compares several pictures.
NEW_VIEW = Rate("new-view", 30, 10 * MINUTES)
# For each account. Each one saves about 25 items.
SAMPLE = Rate("sample", 10, 10 * MINUTES)


class TooMany(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("too many requests")
        self.retry_after = retry_after


class Limiter:
    """Counts in the table, because each Lambda only sees its own share. There is none on Ring's events:
    Ring doesn't send one again after a 4xx answer, so it would be lost."""

    def __init__(self, store: Store, key: str) -> None:
        self.store = store
        self._key = key.encode()

    def check(self, rate: Rate, who: str) -> None:
        """Raises TooMany. `who` is only stored as a hash that can't be turned back without our key."""
        name = hmac.new(self._key, f"limit:{who}".encode(), hashlib.sha256).hexdigest()[:32]
        if self.store.count_hit(rate.name, name, rate.seconds) > rate.times:
            raise TooMany(rate.seconds - int(time.time()) % rate.seconds)

    def check_address(self, rate: Rate, request: Request) -> None:
        # From API Gateway, not from a header that anyone can send.
        self.check(rate, request.client.host if request.client else "unknown")


class BodyLimit:
    """Refuses a request that is larger than any of ours, before anything reads it."""

    def __init__(self, app, usual: int, special: dict[str, int]) -> None:
        self.app, self.usual, self.special = app, usual, special

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.special.get(scope["path"], self.usual)
        parts, size, more = [], 0, True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return
            parts.append(message.get("body", b""))
            size += len(parts[-1])
            more = message.get("more_body", False)
            if size > limit:
                await JSONResponse({"detail": "too large"}, status_code=413)(scope, receive, send)
                return
        body, given = b"".join(parts), False

        async def replay():
            nonlocal given
            if given:
                return await receive()
            given = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)
