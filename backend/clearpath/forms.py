"""Making sure a form that signs someone in was filled in on our own page, in the same browser.

Other forms need the sign-in cookie, which browsers don't send along from another website
(SameSite=Lax). The forms here come before there is one. Without this check, another website could
send them from someone's browser and sign it in to an account that isn't theirs.

The page sets a random cookie and repeats it in the form. Another website can neither read nor set it.
"""

from __future__ import annotations

import re
import secrets

from fastapi import Request
from fastapi.responses import Response

COOKIE = "__Host-clearpath-form"
FIELD = "form_token"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def from_elsewhere(request: Request) -> bool:
    """Whether the browser says that another website started this request."""
    return request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")


def form_token(request: Request) -> str:
    """This browser's token. Two open tabs share it, so neither stops working."""
    current = request.cookies.get(COOKIE, "")
    return current if _TOKEN.fullmatch(current) else secrets.token_urlsafe(32)


def hidden(token: str) -> str:
    return f'<input type="hidden" name="{FIELD}" value="{token}">'


def keep(response: Response, token: str) -> Response:
    """Every page with such a form has to be sent through this."""
    response.set_cookie(COOKIE, token, max_age=24 * 60 * 60, path="/", secure=True, httponly=True, samesite="strict")
    return response


def is_ours(request: Request, sent: str) -> bool:
    current = request.cookies.get(COOKIE, "")
    if from_elsewhere(request) or not _TOKEN.fullmatch(current):
        return False
    return secrets.compare_digest(current.encode(), sent.encode())
