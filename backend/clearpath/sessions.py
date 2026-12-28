"""Keeping a resident signed in to ClearPath's own pages.

There is no password. Finishing account linking proves who the resident is: the
nonce matched tokens Ring gave us for that account. So linking signs them in on
that browser with a cookie, which is Ring's recommended "passwordless" approach.
On another browser, a code sent to their confirmed alert address does it (alert_pages.py).

The cookie holds the account id and a random token. Only a hash of the token is
stored, next to the account's other data, so removing ClearPath in the Ring app
signs every browser out.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response

from .i18n import remember_language, t
from .store import RESIDENT_ID, Store, TokenRecord

# The __Host- prefix makes browsers insist on Secure, Path=/ and no Domain.
COOKIE = "__Host-clearpath"
# Counted from the last visit to one of the main pages.
SESSION_SECONDS = 90 * 24 * 60 * 60


@dataclass(frozen=True)
class Session:
    account: TokenRecord
    token_hash: str
    cookie: str


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def join_token(account_id: str, token: str) -> str:
    """An account id and a secret in one string that is safe in cookies and links."""
    account = base64.urlsafe_b64encode(account_id.encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"{account}.{token}"


def split_token(text: str) -> tuple[str, str] | None:
    account, _, token = text.partition(".")
    try:
        account_id = base64.urlsafe_b64decode(account + "=" * (-len(account) % 4)).decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    return (account_id, token) if account_id and token else None


def _set_cookie(response: Response, value: str) -> None:
    response.set_cookie(
        COOKIE, value, max_age=SESSION_SECONDS, path="/", secure=True, httponly=True, samesite="lax"
    )


def sign_in(store: Store, response: Response, account_id: str) -> None:
    token = secrets.token_urlsafe(32)
    store.put_session(account_id, _hash(token), SESSION_SECONDS)
    _set_cookie(response, join_token(account_id, token))


def current_session(store: Store, request: Request) -> Session | None:
    """The signed-in resident, or None. The account must still be linked."""
    cookie = request.cookies.get(COOKIE)
    parsed = split_token(cookie) if cookie else None
    if not cookie or not parsed:
        return None
    account_id, token = parsed
    if not store.has_session(account_id, _hash(token)):
        return None
    account = store.get_linked(account_id)
    return Session(account, _hash(token), cookie) if account else None


def session_required(store: Store) -> Callable[[Request], Session]:
    """A FastAPI dependency for addresses under /api."""

    def require_session(request: Request) -> Session:
        session = current_session(store, request)
        if session is None:
            raise HTTPException(401, t("Please sign in again."))
        return session

    return require_session


def renew(store: Store, response: Response, session: Session) -> None:
    store.put_session(session.account.account_id, session.token_hash, SESSION_SECONDS)
    _set_cookie(response, session.cookie)
    remember_language(store, session.account.account_id, RESIDENT_ID)


def sign_out(store: Store, response: Response, session: Session | None) -> None:
    if session:
        store.delete_session(session.account.account_id, session.token_hash)
        forget_devices(store, session.account.account_id, RESIDENT_ID, session.token_hash)
    clear_cookie(response)


def forget_devices(store: Store, account_id: str, person: str, session_hash: str) -> None:
    """Signing out of a browser also stops its notifications."""
    for device in store.list_devices(account_id, person):
        if device.session_hash == session_hash:
            store.delete_device(account_id, person, device.id)


def clear_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
