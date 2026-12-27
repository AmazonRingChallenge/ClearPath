"""The people a resident invites to help, and what they say they did about a finding.

Ring doesn't let shared users connect apps, so family can't sign in the way the resident
does. The resident makes a link that works once, for one named person. Opening it and
pressing Join signs that browser in with a cookie of its own:

  resident  __Host-clearpath          sessions.current_session
  family    __Host-clearpath-family   current_family_session, below

Neither is accepted in place of the other, so nothing written for the resident can be
reached by family. Every family request reads the member again, so removing someone or
changing what they may see works from their next click.

Only hashes of links and cookies are stored.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace

from fastapi import Request, Response

from .sessions import forget_devices
from .store import FINDING_DAYS, Finding, Member, Store, Task

COOKIE = "__Host-clearpath-family"
SESSION_SECONDS = 90 * 24 * 60 * 60  # counted from the last visit
INVITE_SECONDS = 7 * 24 * 60 * 60
MAX_MEMBERS = 10
MAX_INVITE_EMAILS_A_DAY = 20

RESIDENT = ""  # Task.by when the resident did it


@dataclass(frozen=True)
class FamilySession:
    member: Member
    token_hash: str
    cookie: str


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def pack(account_id: str, *parts: str) -> str:
    account = base64.urlsafe_b64encode(account_id.encode("utf-8")).rstrip(b"=").decode("ascii")
    return ".".join((account, *parts))


def unpack(text: str, count: int) -> list[str] | None:
    account, *parts = text.split(".")
    try:
        account_id = base64.urlsafe_b64decode(account + "=" * (-len(account) % 4)).decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    return [account_id, *parts] if account_id and len(parts) == count and all(parts) else None


# ── Names ──────────────────────────────────────────────────────────────────

# Names go into emails to people who haven't signed up. Nothing in one may turn into a link.
_NOT_IN_A_NAME = re.compile(r"[^\w\s.,'’()&-]|\.\w{2,}|_", re.UNICODE)


def clean_name(text: str) -> str | None:
    """A name with tidy spaces, or None if it can't be used."""
    name = " ".join(text.split())
    return name if 0 < len(name) <= 40 and not _NOT_IN_A_NAME.search(name) else None


# ── Invitations ────────────────────────────────────────────────────────────


def new_member(
    account_id: str, name: str, home_name: str, cameras: list[str], pictures: bool, email: str | None
) -> tuple[Member, str]:
    """Someone new, and the token for their invitation link."""
    member = Member(
        account_id=account_id,
        member_id=secrets.token_hex(8),
        name=name,
        home_name=home_name,
        cameras=cameras,
        pictures=pictures,
        created_at=int(time.time()),
        email=email,
    )
    token, changes = _new_link(member)
    return replace(member, **changes), token


def _new_link(member: Member) -> tuple[str, dict]:
    secret = secrets.token_urlsafe(32)
    changes = {"invite_hash": _hash(secret), "invite_expires": int(time.time()) + INVITE_SECONDS}
    return pack(member.account_id, member.member_id, secret), changes


def renew_invite(store: Store, member: Member) -> str | None:
    """A new link for someone already on the list. The previous link stops working. None if they were removed."""
    token, changes = _new_link(member)
    return token if store.update_member(member.account_id, member.member_id, **changes) else None


def look_at_invite(store: Store, token: str) -> Member | None:
    """Whose invitation this is, if it still works. Doesn't use it up."""
    parts = unpack(token, 2)
    if parts is None:
        return None
    account_id, member_id, secret = parts
    member = store.get_member(account_id, member_id)
    if member is None or not member.invite_hash or member.invite_expires <= time.time():
        return None
    if not secrets.compare_digest(member.invite_hash, _hash(secret)) or store.get_linked(account_id) is None:
        return None
    return member


def join(store: Store, response: Response, token: str) -> Member | None:
    """Use the invitation up and sign this browser in."""
    if look_at_invite(store, token) is None:
        return None
    account_id, member_id, secret = unpack(token, 2)
    member = store.accept_invite(account_id, member_id, _hash(secret))
    if member is None:  # someone else used it, or the resident removed them, a moment ago
        return None
    sign_in(store, response, member)
    return member


# ── Staying signed in ──────────────────────────────────────────────────────


def _set_cookie(response: Response, value: str) -> None:
    response.set_cookie(
        COOKIE, value, max_age=SESSION_SECONDS, path="/", secure=True, httponly=True, samesite="lax"
    )


def sign_in(store: Store, response: Response, member: Member) -> None:
    session = secrets.token_urlsafe(32)
    store.put_family_session(member.account_id, member.member_id, _hash(session), SESSION_SECONDS)
    _set_cookie(response, pack(member.account_id, session))


def current_family_session(store: Store, request: Request) -> FamilySession | None:
    """The signed-in family member, or None. They must still be on the list and the account still linked."""
    cookie = request.cookies.get(COOKIE)
    parts = unpack(cookie, 1) if cookie else None
    if not cookie or parts is None:
        return None
    account_id, token = parts
    member_id = store.family_session_member(account_id, _hash(token))
    member = store.get_member(account_id, member_id) if member_id else None
    if member is None or store.get_linked(account_id) is None:
        return None
    return FamilySession(member, _hash(token), cookie)


def renew(store: Store, response: Response, session: FamilySession) -> None:
    member = session.member
    store.put_family_session(member.account_id, member.member_id, session.token_hash, SESSION_SECONDS)
    _set_cookie(response, session.cookie)


def sign_out(store: Store, response: Response, session: FamilySession | None) -> None:
    if session:
        store.delete_family_session(session.member.account_id, session.token_hash)
        forget_devices(store, session.member.account_id, session.member.member_id, session.token_hash)
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")


# ── Tasks ──────────────────────────────────────────────────────────────────


class TaskConflict(Exception):
    """The change doesn't fit what happened in the meantime. The text is for the person."""


@dataclass(frozen=True)
class TaskView:
    state: str  # open, handling or resolved
    by: str | None = None  # a member id or RESIDENT, when it isn't open
    at_ms: int | None = None
    seen_again: bool = False  # someone said it was dealt with, but a later picture still shows it


def task_view(finding: Finding, task: Task | None, member_ids: Iterable[str]) -> TaskView:
    """Where things stand now. A person's word doesn't outlive the evidence: something marked
    resolved is open again if a later picture shows it. If the person handling it was removed,
    nobody is handling it."""
    if task is None or task.state == "open":
        return TaskView("open")
    if task.state == "resolved" and finding.seen_ms > task.at_ms:
        return TaskView("open", seen_again=True)
    if task.state == "handling" and task.by != RESIDENT and task.by not in member_ids:
        return TaskView("open")
    return TaskView(task.state, task.by, task.at_ms)


def change_task(store: Store, finding: Finding, action: str, by: str) -> TaskView:
    """`action` is handle, release or resolve. `by` is a member id, or RESIDENT."""
    if finding.ended_ms:
        raise TaskConflict("This spot already looks clear again.")
    members = {m.member_id: m for m in store.list_members(finding.account_id)}
    for _ in range(3):  # two people can press at the same time
        task = store.get_task(finding.account_id, finding.id)
        now = task_view(finding, task, members)
        if now.state == "resolved":
            raise TaskConflict("Someone already marked this as moved. ClearPath will check the next picture.")
        if action == "handle" and now.state == "handling":
            if now.by == by:
                return now
            name = members[now.by].name if now.by in members else "The resident"
            raise TaskConflict(f"{name} is already taking care of this.")
        if action == "release" and (now.state != "handling" or by not in (now.by, RESIDENT)):
            raise TaskConflict("You're not the one taking care of this right now.")
        version = task.version if task else 0
        new = Task(
            account_id=finding.account_id,
            finding_id=finding.id,
            state={"handle": "handling", "release": "open", "resolve": "resolved"}[action],
            by=by,
            at_ms=int(time.time() * 1000),
            # As long as its finding is kept. Later pictures push that date out, so allow for a full
            # history period after an obstruction that stays a while.
            expires_at=int(time.time()) + 3 * FINDING_DAYS * 24 * 60 * 60,
            version=version + 1,
        )
        if store.put_task(new, expected_version=version):
            return task_view(finding, new, members)
    raise TaskConflict("Someone else changed this at the same moment. Please try again.")
