"""The people a resident invites to help, and what they say they did about a finding.

Ring doesn't let shared users connect apps, so family can't sign in the way the resident
does. The resident makes a link that works once, for one named person. Opening it and
pressing Join signs that browser in with a cookie of its own, which can hold several homes:

  resident  __Host-clearpath          sessions.current_session
  family    __Host-clearpath-family   current_homes, below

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

from .i18n import remember_language, t
from .sessions import forget_devices
from .store import FINDING_DAYS, Finding, Member, Store, Task

COOKIE = "__Host-clearpath-family"
SESSION_SECONDS = 90 * 24 * 60 * 60  # counted from the last visit
INVITE_SECONDS = 7 * 24 * 60 * 60
SEEN_EVERY_SECONDS = 60 * 60
MAX_MEMBERS = 10
MAX_INVITE_EMAILS_A_DAY = 20
# Homes one browser can be signed in to. Browsers drop a cookie over 4,096 bytes.
MAX_HOMES = 20
MAX_COOKIE = 3800
_SEPARATOR = "~"

RESIDENT = ""  # Task.by when the resident did it


@dataclass(frozen=True)
class FamilySession:
    member: Member
    token_hash: str
    entry: str  # its part of the cookie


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


def _joined_just_now(store: Store, token: str, attempt: str) -> Member | None:
    """Whose invitation this browser used a moment ago, if the answer got lost on the way."""
    parts = unpack(token, 2)
    member = store.get_member(parts[0], parts[1]) if parts and attempt else None
    if member is None or not member.used_hash or not member.used_by or member.used_until <= time.time():
        return None
    same = secrets.compare_digest(member.used_hash, _hash(parts[2])) and secrets.compare_digest(member.used_by, _hash(attempt))
    return member if same and store.get_linked(member.account_id) else None


def join(store: Store, request: Request, response: Response, token: str, attempt: str = "") -> Member | None:
    """Use the invitation up and sign this browser in, next to the homes it's already signed in to.
    `attempt` is a secret of the page that asks: with it, the same page can ask again for a few minutes.
    Raises HomesFull, with the invitation still unused, if there's no room."""
    invited = look_at_invite(store, token)
    if invited is None:
        if again := _joined_just_now(store, token, attempt):
            _carry_out(store, response, _plan(store, request, [again]))
        return again
    plan = _plan(store, request, [invited])
    account_id, member_id, secret = unpack(token, 2)
    session = _hash(plan.new[0][1])
    used_by = _hash(attempt) if attempt else ""
    member = store.accept_invite(account_id, member_id, _hash(secret), session, SESSION_SECONDS, used_by)
    if member is None:  # someone else used it, or the resident removed them, a moment ago
        return None
    _carry_out(store, response, plan)
    return member


def sign_in(store: Store, request: Request, response: Response, members: list[Member]) -> None:
    """Sign this browser in as people who have joined already, next to its other homes. May raise HomesFull."""
    _carry_out(store, response, _plan(store, request, members))


@dataclass(frozen=True)
class _Plan:
    new: list[tuple[Member, str]]  # with the token of each new sign-in
    replaced: list[FamilySession]
    entries: list[str]


def _plan(store: Store, request: Request, members: list[Member]) -> _Plan:
    """What signing in would change. Raises HomesFull while nothing has changed yet."""
    homes = current_homes(store, request)
    accounts = {m.account_id for m in members}
    kept = [h.entry for h in homes if h.member.account_id not in accounts]
    new = [(m, secrets.token_urlsafe(32)) for m in members]
    entries = [*kept, *(pack(m.account_id, token) for m, token in new)]
    if len(entries) > MAX_HOMES or len(_SEPARATOR.join(entries)) > MAX_COOKIE:
        raise HomesFull
    return _Plan(new, [h for h in homes if h.member.account_id in accounts], entries)


def _carry_out(store: Store, response: Response, plan: _Plan) -> None:
    for member, token in plan.new:
        store.put_family_session(member.account_id, member.member_id, _hash(token), SESSION_SECONDS)
    for home in plan.replaced:
        store.delete_family_session(home.member.account_id, home.token_hash)
    _set_cookie(response, plan.entries)


# ── Staying signed in ──────────────────────────────────────────────────────

# One person can help in several homes: a caregiver, or someone with two parents who live apart.
# Every home invites them separately, so the cookie has one entry for each, and losing one says
# nothing about the others. Pages name a home by the member id this person has there.


class HomesFull(Exception):
    """This browser can't be signed in to more homes."""


def _set_cookie(response: Response, entries: list[str]) -> None:
    if not entries:
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return
    value = _SEPARATOR.join(entries)
    response.set_cookie(
        COOKIE, value, max_age=SESSION_SECONDS, path="/", secure=True, httponly=True, samesite="lax"
    )


def _open(store: Store, entry: str) -> FamilySession | None:
    parts = unpack(entry, 1)
    if parts is None:
        return None
    account_id, token = parts
    member_id = store.family_session_member(account_id, _hash(token))
    member = store.get_member(account_id, member_id) if member_id else None
    if member is None or store.get_linked(account_id) is None:
        return None
    return FamilySession(member, _hash(token), entry)


def current_homes(store: Store, request: Request) -> list[FamilySession]:
    """Every home this browser may see now. In each, the person must still be on the list and the
    account still linked."""
    entries = request.cookies.get(COOKIE, "").split(_SEPARATOR)[:MAX_HOMES]
    return [home for entry in entries if (home := _open(store, entry))]


def current_family_session(store: Store, request: Request, home: str = "") -> FamilySession | None:
    """One of those homes, by member id. The id can be left out when there is only one."""
    homes = current_homes(store, request)
    if not home:
        return homes[0] if len(homes) == 1 else None
    return next((h for h in homes if h.member.member_id == home), None)


def renew(store: Store, response: Response, homes: list[FamilySession]) -> None:
    for home in homes:
        store.put_family_session(home.member.account_id, home.member.member_id, home.token_hash, SESSION_SECONDS)
        remember_language(store, home.member.account_id, home.member.member_id)
    _set_cookie(response, [h.entry for h in homes])


def note_seen(store: Store, member: Member) -> None:
    """The resident can see when someone last looked at their home. The page asks every few seconds, so
    not more often than once an hour."""
    now = int(time.time())
    if now - member.seen_at >= SEEN_EVERY_SECONDS:
        store.update_member(member.account_id, member.member_id, seen_at=now)


def sign_out(store: Store, response: Response, homes: list[FamilySession]) -> None:
    for home in homes:
        store.delete_family_session(home.member.account_id, home.token_hash)
        forget_devices(store, home.member.account_id, home.member.member_id, home.token_hash)
    _set_cookie(response, [])


def leave(store: Store, request: Request, response: Response, member: Member) -> None:
    others = [h for h in current_homes(store, request) if h.member.account_id != member.account_id]
    store.remove_member(member.account_id, member.member_id)
    _set_cookie(response, [h.entry for h in others])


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
        raise TaskConflict(t("This spot already looks clear again."))
    members = {m.member_id: m for m in store.list_members(finding.account_id)}
    for _ in range(3):  # two people can press at the same time
        task = store.get_task(finding.account_id, finding.id)
        now = task_view(finding, task, members)
        if now.state == "resolved":
            raise TaskConflict(t("Someone already marked this as moved. ClearPath will check the next picture."))
        if action == "handle" and now.state == "handling":
            if now.by == by:
                return now
            name = members[now.by].name if now.by in members else t("The resident")
            raise TaskConflict(t("{name} is already taking care of this.", name=name))
        if action == "release" and (now.state != "handling" or by not in (now.by, RESIDENT)):
            raise TaskConflict(t("You're not the one taking care of this right now."))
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
    raise TaskConflict(t("Someone else changed this at the same moment. Please try again."))
