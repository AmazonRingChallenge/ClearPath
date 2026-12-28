"""Persistence for Ring tokens, walking routes, sign-ins, webhook de-duplication and refresh locks.

DynamoDB single-table layout (PK / SK):

  ACCOUNT#<ring_account_id> / PENDING        tokens between exchange and link (15 min TTL)
  ACCOUNT#<ring_account_id> / TOKEN          the linked account's current token pair
  ACCOUNT#<ring_account_id> / REFRESH_LOCK   short lease so only one refresh runs at a time
  ACCOUNT#<ring_account_id> / SESSION#<hash>     a browser the resident is signed in on (TTL)
  ACCOUNT#<ring_account_id> / CAMERA#<camera>    what the resident calls a camera, or that it's off
  ACCOUNT#<ring_account_id> / ROUTE#<route key>  a walking route drawn for a camera
  ACCOUNT#<ring_account_id> / WATCH#<route key>  what is new on that route, and for how long
  ACCOUNT#<ring_account_id> / ALERTS             the address alerts go to, and how often
  ACCOUNT#<ring_account_id> / MEMBER#<id>        someone the resident invited, and what they may see
  ACCOUNT#<ring_account_id> / FSESSION#<hash>    a browser that person is signed in on (TTL)
  ACCOUNT#<ring_account_id> / TASK#<finding id>  who is handling a possible obstruction (TTL)
  ACCOUNT#<ring_account_id> / INVITES#<day>      invitations emailed that day, to limit them (TTL)
  ACCOUNT#<ring_account_id> / FINDING#<id>       a possible obstruction, for the history page (TTL)
  ACCOUNT#<ring_account_id> / LESSON#<id>        a mistake the resident pointed out (learning.py)
  ACCOUNT#<ring_account_id> / NOTIFY#<person>    which notifications they chose, and what they were told
  ACCOUNT#<ring_account_id> / DEVICE#<person>#<hash>   a phone or computer that gets them
  ACCOUNT#<ring_account_id> / CODE#<hash>        points to a CODE item, so deleting the account finds it (TTL)
  CODE#<hash>               / SIGN_IN        a code to sign in on another device, for 10 minutes (TTL)
  APP                       / PUSH_KEY       our own key for sending notifications, made on first use
  WEBHOOK#<request_id>      / SEEN           de-duplication marker (2 day TTL)
  DELETION#<reference>      / AUDIT          proof that an account was deleted (2 year TTL)

A route key is the camera for the first route on it, and <camera>#<route id> for the others.
Routes from before there could be several are the first one, so they need no change.

Everything about a person goes under ACCOUNT#<ring_account_id>: delete_account removes that
whole partition. Anything stored elsewhere needs its own deletion there. <person> is a member's
id, or "resident".

`status` ("pending" or "linked") is indexed by StatusIndex so pending links
can be matched against a nonce and linked accounts can be refreshed in bulk.
Only the data needed is stored: nothing that names the resident, and no email address unless
they give one for alerts. For the people they invite, a name and (optionally) an email address.
Images are kept in S3 (images.py), not here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Protocol

PENDING_TTL_SECONDS = 15 * 60
WEBHOOK_TTL_SECONDS = 2 * 24 * 60 * 60
DELETION_TTL_SECONDS = 2 * 365 * 24 * 60 * 60
# How long the history goes back. Counted from when a finding was last seen or ended.
FINDING_DAYS = 30

FIRST_ROUTE = "1"


def route_key(camera: str, route_id: str) -> str:
    """Names one route within an account. Camera ids never contain a #."""
    return camera if route_id == FIRST_ROUTE else f"{camera}#{route_id}"


@dataclass
class TokenRecord:
    account_id: str
    access_token: str
    refresh_token: str
    expires_at: int  # epoch seconds
    updated_at: int  # epoch seconds
    account_identifier: str = "ClearPath account"  # masked label Ring shows the resident


@dataclass
class Camera:
    """What the resident chose for a camera. One they never changed anything for has no entry."""

    account_id: str
    camera: str
    name: str = ""
    off: bool = False  # ClearPath keeps no pictures from it


@dataclass
class WalkingRoute:
    account_id: str
    camera: str  # device id, plus /component for devices with several cameras (see images.image_key)
    taken_ms: int  # the approved reference image
    points: list[tuple[float, float]]  # polygon corners, as shares of the image's width and height
    updated_at: int  # epoch seconds
    also_clear: list[int] = field(default_factory=list)  # more approved pictures, for other light
    route_id: str = FIRST_ROUTE
    name: str = ""
    created_ms: int = 0  # for their order; 0 for routes from before there could be several

    # Epoch seconds. When watching began here, kept when the route changes. 0 if saved before this was recorded.
    first_saved_at: int = 0

    @property
    def key(self) -> str:
        return route_key(self.camera, self.route_id)

    @property
    def version(self) -> str:
        """Changes whenever the route or an approved picture does, so older findings no longer apply.
        A new name changes nothing."""
        parts = json.dumps([self.updated_at, self.taken_ms, self.points, self.also_clear])
        return hashlib.sha256(parts.encode()).hexdigest()[:16]


@dataclass
class WatchedThing:
    """Something that isn't in the approved pictures (see obstructions.py)."""

    mask: str  # the spot it covers, packed
    first_ms: int
    seen_ms: int  # the newest picture that shows it
    counted_ms: int  # the newest one that counted as a sighting
    shift: tuple[int, int]
    box: list[float]  # left, top, right, bottom in that picture, as shares of its width and height
    sightings: int = 1
    covered: int = 0  # pictures in a row where something was in front of it
    flagged_ms: int = 0  # when it became a possible obstruction; 0 if it isn't one
    name: str | None = None  # one of things.THINGS, if ClearPath is sure enough
    look: str = ""  # what the spot looks like, to recognise it later (naming.py)
    looks: int = 0  # how many pictures it was named from
    quiet: str | None = None  # the lesson that says not to point this out


@dataclass
class RouteWatch:
    account_id: str
    camera: str
    route_version: str
    last_ms: int  # the newest picture looked at
    checked_ms: int = 0  # the newest one that could be compared
    problem: str | None = None  # why the newest one couldn't be: moved, night, dark
    problem_count: int = 0
    problem_since_ms: int = 0  # the first of those pictures in a row
    things: list[WatchedThing] = field(default_factory=list)
    version: int = 0  # for conditional writes
    route_id: str = FIRST_ROUTE

    @property
    def key(self) -> str:
        return route_key(self.camera, self.route_id)

    def finding_id(self, thing: WatchedThing) -> str:
        """A thing keeps its spot (mask) for as long as it's watched, so this stays the same."""
        # Two routes can cross, and then the same thing is on both.
        spot = thing.mask if self.route_id == FIRST_ROUTE else f"{self.route_id} {thing.mask}"
        return f"{thing.flagged_ms}-{hashlib.sha256(spot.encode()).hexdigest()[:8]}"


@dataclass(frozen=True)
class Deletion:
    """An audit entry for one deletion request (see deletion.py). Holds no account id."""

    reference: str  # shown to the resident
    account_hash: str
    source: str  # "clearpath" (asked on our page) or "ring" (removed ClearPath in the Ring app)
    requested_at: int  # epoch seconds
    completed_at: int = 0  # 0 until everything is gone


@dataclass
class AlertSettings:
    """Email alerts to the resident (see alerts.py and alert_pages.py)."""

    account_id: str
    link_token: str  # in the links of every email we send; see alerts.py for what it allows
    email: str | None = None  # confirmed with a code
    enabled: bool = False
    every_days: int = 1  # at most one alert in this many days
    last_sent_at: int = 0  # epoch seconds
    alerted: dict[str, int] = field(default_factory=dict)  # route key -> flagged_ms of the newest thing told about
    # A code we emailed, to confirm `code_email` or to sign in. Hashing six digits would hide nothing.
    code: str | None = None
    code_for: str = ""  # "address" or "sign-in"
    code_email: str = ""
    code_until: int = 0
    code_tries: int = 0
    mails_at: list[int] = field(default_factory=list)  # codes and test emails, to limit how many we send
    version: int = 0  # for conditional writes


@dataclass
class Finding:
    """One possible obstruction, from being flagged until it's gone. Times and a spot, no picture."""

    account_id: str
    id: str  # starts with flagged_ms, so ids sort by time
    camera: str
    first_ms: int  # the first picture that showed it
    flagged_ms: int
    seen_ms: int  # the newest picture that shows it; the picture itself is deleted after 7 days
    box: list[float]  # as in WatchedThing
    ended_ms: int = 0  # 0 while it's still there
    ended: str | None = None  # cleared: a picture showed the route clear. dismissed: the resident
    # said nothing was there. restarted: the route or its approved pictures changed. removed: the route was removed.
    route_id: str = FIRST_ROUTE
    name: str | None = None  # as in WatchedThing
    look: str = ""

    @property
    def expires_at(self) -> int:
        return (self.ended_ms or self.seen_ms) // 1000 + FINDING_DAYS * 24 * 60 * 60


@dataclass(frozen=True)
class Lesson:
    """Something the resident told ClearPath about a finding (see learning.py). Holds no picture."""

    account_id: str
    id: str
    kind: str  # nothing, belongs, name or habit
    at_ms: int
    camera: str = ""
    box: list[float] = field(default_factory=list)  # as in WatchedThing
    look: str = ""
    name: str | None = None  # what it was called; for the kind "name", what it's really called


@dataclass
class Member:
    """Someone the resident invited to help (see family.py)."""

    account_id: str
    member_id: str
    name: str
    home_name: str  # what the invitation calls the resident's home
    cameras: list[str]  # the only cameras whose findings this person sees
    pictures: bool  # whether they also see the pictures
    created_at: int  # epoch seconds
    email: str | None = None
    joined_at: int = 0  # 0 until they first accept
    invite_hash: str | None = None  # the one invitation link that works now
    invite_expires: int = 0
    # Email alerts, which only this person can turn on (see alerts.py).
    alert_days: int = 0  # at most one email in this many days; 0 is off
    alert_confirmed: str | None = None  # the address they confirmed
    alert_key: str | None = None  # in the links of emails to them
    alert_sent_at: int = 0
    alerted: dict[str, int] = field(default_factory=dict)  # as in AlertSettings


@dataclass
class Task:
    """What someone said they did about a finding. Without one, nobody has responded yet."""

    account_id: str
    finding_id: str
    state: str  # open, handling or resolved
    by: str  # a member id, or "" for the resident
    at_ms: int
    expires_at: int  # epoch seconds
    version: int = 0  # for conditional writes


RESIDENT_ID = "resident"  # NotifySettings.person and Device.person, when it isn't a member id


@dataclass
class NotifySettings:
    """What one person, the resident or someone invited, chose to hear about (see reminders.py).
    Alerts by email have their own settings, in AlertSettings and Member."""

    account_id: str
    person: str  # a member id or RESIDENT_ID
    zone: str = "America/New_York"  # from their browser, such as America/Chicago
    alerts: bool = False  # possible obstructions, on their devices
    bedtime: bool = False
    bedtime_at: int = 21 * 60  # minutes after midnight
    weekly: bool = False
    moved: bool = True  # the camera moved, so the route can't be checked. Only the resident gets this
    alert_sent_at: int = 0  # epoch seconds
    alerted: dict[str, int] = field(default_factory=dict)  # as in AlertSettings, for notifications
    moved_sent_at: int = 0
    moved_told: dict[str, str] = field(default_factory=dict)  # route key -> which time it moved (reminders.moved_time)
    bedtime_day: str = ""  # the last date it went out, where they are
    weekly_day: str = ""
    weekly_email_at: int = 0  # epoch seconds
    language: str = ""  # for messages to them, such as "es". Empty until they open a page (i18n.py)
    tests_at: list[int] = field(default_factory=list)
    # Only on the resident's: whether family is told one after another instead of all at once.
    turn_hours: int = 0  # 0 is all at once
    turn_order: list[str] = field(default_factory=list)  # member ids; anyone missing comes last
    version: int = 0  # for conditional writes


@dataclass(frozen=True)
class Device:
    """A browser that gets notifications. The address and keys come from the browser."""

    account_id: str
    person: str
    endpoint: str
    p256dh: str
    auth: str
    session_hash: str  # the sign-in it belongs to, so signing out stops them
    added_at: int  # epoch seconds

    @property
    def id(self) -> str:
        return hashlib.sha256(self.endpoint.encode()).hexdigest()[:32]


def _route_order(route: WalkingRoute) -> tuple[int, str]:
    return route.created_ms, route.key


def _lesson_order(lesson: Lesson) -> tuple[int, str]:
    return -lesson.at_ms, lesson.id


def _member_order(member: Member) -> tuple[int, str]:
    return member.created_at, member.member_id


class Store(Protocol):
    def put_pending(self, record: TokenRecord) -> None: ...
    def list_pending(self) -> list[TokenRecord]: ...
    def promote_pending(self, account_id: str) -> TokenRecord | None: ...
    def get_linked(self, account_id: str) -> TokenRecord | None: ...
    def list_linked(self) -> list[TokenRecord]: ...
    def replace_linked(self, record: TokenRecord, expected_refresh_token: str) -> bool: ...
    def acquire_refresh_lock(self, account_id: str, lease_seconds: int) -> str | None: ...
    def release_refresh_lock(self, account_id: str, owner: str) -> None: ...
    def mark_webhook_seen(self, request_id: str) -> bool: ...
    def unmark_webhook_seen(self, request_id: str) -> None: ...
    def put_session(self, account_id: str, token_hash: str, seconds: int) -> None: ...
    def has_session(self, account_id: str, token_hash: str) -> bool: ...
    def delete_session(self, account_id: str, token_hash: str) -> None: ...
    def put_route(self, route: WalkingRoute) -> WalkingRoute | None: ...  # returns the one it replaced
    def list_routes(self, account_id: str) -> list[WalkingRoute]: ...  # oldest first
    def remove_route(self, account_id: str, camera: str, route_id: str) -> None: ...  # and its watch
    def put_camera(self, camera: Camera) -> None: ...
    def get_camera(self, account_id: str, camera: str) -> Camera | None: ...
    def list_cameras(self, account_id: str) -> list[Camera]: ...
    def get_watch(self, account_id: str, camera: str, route_id: str = FIRST_ROUTE) -> RouteWatch | None: ...
    def put_watch(self, watch: RouteWatch, expected_version: int) -> bool: ...  # 0 means none exists yet
    def get_alerts(self, account_id: str) -> AlertSettings | None: ...
    def put_alerts(self, settings: AlertSettings) -> bool: ...  # False if someone else saved first
    def unlink(self, account_id: str) -> TokenRecord | None: ...  # deletes the tokens, returning the linked ones
    def put_finding(self, finding: Finding) -> None: ...  # new, or seen again; never reopens an ended one
    def end_finding(self, account_id: str, finding_id: str, ended_ms: int, ended: str) -> bool: ...  # False if it had
    def get_finding(self, account_id: str, finding_id: str) -> Finding | None: ...
    def list_findings(self, account_id: str) -> list[Finding]: ...  # newest first
    def change_finding(self, account_id: str, finding_id: str, **changes) -> Finding | None: ...  # name or ended
    def put_lesson(self, lesson: Lesson) -> None: ...
    def list_lessons(self, account_id: str) -> list[Lesson]: ...  # newest first
    def delete_lesson(self, account_id: str, lesson_id: str) -> None: ...
    def add_member(self, member: Member) -> None: ...
    def get_member(self, account_id: str, member_id: str) -> Member | None: ...
    def list_members(self, account_id: str) -> list[Member]: ...
    def update_member(self, account_id: str, member_id: str, **changes) -> Member | None: ...  # None if removed
    def claim_family_alert(self, member: Member, sent_at: int, alerted: dict[str, int]) -> bool: ...  # False if late
    def accept_invite(self, account_id: str, member_id: str, invite_hash: str) -> Member | None: ...  # works once
    def remove_member(self, account_id: str, member_id: str) -> None: ...  # and signs them out
    def put_family_session(self, account_id: str, member_id: str, token_hash: str, seconds: int) -> None: ...
    def family_session_member(self, account_id: str, token_hash: str) -> str | None: ...
    def delete_family_session(self, account_id: str, token_hash: str) -> None: ...
    def get_task(self, account_id: str, finding_id: str) -> Task | None: ...
    def list_tasks(self, account_id: str) -> list[Task]: ...
    def put_task(self, task: Task, expected_version: int) -> bool: ...  # 0 means none exists yet
    def count_invite_email(self, account_id: str, day: str) -> int: ...  # how many that day, with this one
    def get_notify(self, account_id: str, person: str) -> NotifySettings | None: ...
    def put_notify(self, settings: NotifySettings) -> bool: ...  # False if someone else saved first
    def put_device(self, device: Device) -> None: ...
    def list_devices(self, account_id: str, person: str) -> list[Device]: ...  # oldest first
    def delete_device(self, account_id: str, person: str, device_id: str) -> None: ...
    def push_key(self, new: Callable[[], str]) -> str: ...  # the saved key, or `new()` saved now
    # `people` has an account and a person for each home the code signs in to.
    def put_sign_in_code(self, code_hash: str, people: list[tuple[str, str]], seconds: int) -> None: ...
    def use_sign_in_code(self, code_hash: str) -> list[tuple[str, str]]: ...  # works once; empty if it doesn't
    def delete_account(self, account_id: str) -> None: ...
    def put_deletion(self, entry: Deletion) -> None: ...
    def get_deletion(self, reference: str) -> Deletion | None: ...


# ── In-memory store (tests and local runs) ─────────────────────────────────


class MemoryStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.pending: dict[str, tuple[TokenRecord, int]] = {}
        self.linked: dict[str, TokenRecord] = {}
        self.locks: dict[str, tuple[str, float]] = {}
        self.webhooks: set[str] = set()
        self.sessions: dict[tuple[str, str], float] = {}
        self.routes: dict[tuple[str, str], WalkingRoute] = {}
        self.watches: dict[tuple[str, str], RouteWatch] = {}
        self.cameras: dict[tuple[str, str], Camera] = {}
        self.alerts: dict[str, AlertSettings] = {}
        self.members: dict[tuple[str, str], Member] = {}
        self.family_sessions: dict[tuple[str, str], tuple[str, float]] = {}
        self.tasks: dict[tuple[str, str], Task] = {}
        self.invite_emails: dict[tuple[str, str], int] = {}
        self.deletions: dict[str, Deletion] = {}
        self.findings: dict[tuple[str, str], Finding] = {}
        self.lessons: dict[tuple[str, str], Lesson] = {}
        self.notify: dict[tuple[str, str], NotifySettings] = {}
        self.devices: dict[tuple[str, str, str], Device] = {}
        self.sign_in_codes: dict[str, tuple[list[tuple[str, str]], float]] = {}
        self.saved_push_key: str | None = None

    def put_pending(self, record: TokenRecord) -> None:
        with self._lock:
            self.pending[record.account_id] = (record, int(time.time()) + PENDING_TTL_SECONDS)

    def list_pending(self) -> list[TokenRecord]:
        now = time.time()
        with self._lock:
            return [r for r, ttl in self.pending.values() if ttl > now]

    def promote_pending(self, account_id: str) -> TokenRecord | None:
        with self._lock:
            entry = self.pending.pop(account_id, None)
            if not entry or entry[1] <= time.time():
                return None
            self.linked[account_id] = entry[0]
            return entry[0]

    def get_linked(self, account_id: str) -> TokenRecord | None:
        with self._lock:
            return self.linked.get(account_id)

    def list_linked(self) -> list[TokenRecord]:
        with self._lock:
            return list(self.linked.values())

    def replace_linked(self, record: TokenRecord, expected_refresh_token: str) -> bool:
        with self._lock:
            current = self.linked.get(record.account_id)
            if not current or current.refresh_token != expected_refresh_token:
                return False
            self.linked[record.account_id] = record
            return True

    def acquire_refresh_lock(self, account_id: str, lease_seconds: int) -> str | None:
        with self._lock:
            held = self.locks.get(account_id)
            if held and held[1] > time.time():
                return None
            owner = uuid.uuid4().hex
            self.locks[account_id] = (owner, time.time() + lease_seconds)
            return owner

    def release_refresh_lock(self, account_id: str, owner: str) -> None:
        with self._lock:
            if self.locks.get(account_id, ("",))[0] == owner:
                del self.locks[account_id]

    def mark_webhook_seen(self, request_id: str) -> bool:
        with self._lock:
            if request_id in self.webhooks:
                return False
            self.webhooks.add(request_id)
            return True

    def unmark_webhook_seen(self, request_id: str) -> None:
        with self._lock:
            self.webhooks.discard(request_id)

    def put_session(self, account_id: str, token_hash: str, seconds: int) -> None:
        with self._lock:
            self.sessions[account_id, token_hash] = time.time() + seconds

    def has_session(self, account_id: str, token_hash: str) -> bool:
        with self._lock:
            return self.sessions.get((account_id, token_hash), 0) > time.time()

    def delete_session(self, account_id: str, token_hash: str) -> None:
        with self._lock:
            self.sessions.pop((account_id, token_hash), None)

    def put_route(self, route: WalkingRoute) -> WalkingRoute | None:
        with self._lock:
            old = self.routes.get((route.account_id, route.key))
            self.routes[route.account_id, route.key] = route
            return old

    def list_routes(self, account_id: str) -> list[WalkingRoute]:
        with self._lock:
            return sorted((r for (owner, _), r in self.routes.items() if owner == account_id), key=_route_order)

    def remove_route(self, account_id: str, camera: str, route_id: str) -> None:
        with self._lock:
            self.routes.pop((account_id, route_key(camera, route_id)), None)
            self.watches.pop((account_id, route_key(camera, route_id)), None)

    def put_camera(self, camera: Camera) -> None:
        with self._lock:
            self.cameras[camera.account_id, camera.camera] = camera

    def get_camera(self, account_id: str, camera: str) -> Camera | None:
        with self._lock:
            return self.cameras.get((account_id, camera))

    def list_cameras(self, account_id: str) -> list[Camera]:
        with self._lock:
            return [c for (owner, _), c in self.cameras.items() if owner == account_id]

    def get_watch(self, account_id: str, camera: str, route_id: str = FIRST_ROUTE) -> RouteWatch | None:
        with self._lock:
            return copy.deepcopy(self.watches.get((account_id, route_key(camera, route_id))))

    def put_watch(self, watch: RouteWatch, expected_version: int) -> bool:
        with self._lock:
            current = self.watches.get((watch.account_id, watch.key))
            if (current.version if current else 0) != expected_version:
                return False
            self.watches[watch.account_id, watch.key] = watch
            return True

    def get_alerts(self, account_id: str) -> AlertSettings | None:
        with self._lock:
            return copy.deepcopy(self.alerts.get(account_id))

    def put_alerts(self, settings: AlertSettings) -> bool:
        with self._lock:
            current = self.alerts.get(settings.account_id)
            if (current.version if current else 0) != settings.version:
                return False
            self.alerts[settings.account_id] = replace(settings, version=settings.version + 1)
            return True

    def put_finding(self, finding: Finding) -> None:
        with self._lock:
            current = self.findings.get((finding.account_id, finding.id))
            if current is None or (not current.ended_ms and current.seen_ms <= finding.seen_ms):
                self.findings[finding.account_id, finding.id] = finding

    def end_finding(self, account_id: str, finding_id: str, ended_ms: int, ended: str) -> bool:
        with self._lock:
            current = self.findings.get((account_id, finding_id))
            if current is None or current.ended_ms:
                return False
            self.findings[account_id, finding_id] = replace(current, ended_ms=ended_ms, ended=ended)
            return True

    def get_finding(self, account_id: str, finding_id: str) -> Finding | None:
        with self._lock:
            found = self.findings.get((account_id, finding_id))
        return found if found and found.expires_at > time.time() else None

    def list_findings(self, account_id: str) -> list[Finding]:
        with self._lock:
            found = [f for (owner, _), f in self.findings.items() if owner == account_id and f.expires_at > time.time()]
        return sorted(found, key=lambda f: f.id, reverse=True)

    def change_finding(self, account_id: str, finding_id: str, **changes) -> Finding | None:
        with self._lock:
            current = self.findings.get((account_id, finding_id))
            if current is None:
                return None
            self.findings[account_id, finding_id] = replace(current, **changes)
            return self.findings[account_id, finding_id]

    def put_lesson(self, lesson: Lesson) -> None:
        with self._lock:
            self.lessons[lesson.account_id, lesson.id] = lesson

    def list_lessons(self, account_id: str) -> list[Lesson]:
        with self._lock:
            return sorted((x for (a, _), x in self.lessons.items() if a == account_id), key=_lesson_order)

    def delete_lesson(self, account_id: str, lesson_id: str) -> None:
        with self._lock:
            self.lessons.pop((account_id, lesson_id), None)

    def add_member(self, member: Member) -> None:
        with self._lock:
            self.members[member.account_id, member.member_id] = member

    def get_member(self, account_id: str, member_id: str) -> Member | None:
        with self._lock:
            return self.members.get((account_id, member_id))

    def list_members(self, account_id: str) -> list[Member]:
        with self._lock:
            return sorted((m for (a, _), m in self.members.items() if a == account_id), key=_member_order)

    def update_member(self, account_id: str, member_id: str, **changes) -> Member | None:
        with self._lock:
            member = self.members.get((account_id, member_id))
            if member is None:
                return None
            self.members[account_id, member_id] = replace(member, **changes)
            return self.members[account_id, member_id]

    def claim_family_alert(self, member: Member, sent_at: int, alerted: dict[str, int]) -> bool:
        key = member.account_id, member.member_id
        with self._lock:
            current = self.members.get(key)
            if current is None or current.alert_sent_at != member.alert_sent_at:
                return False
            self.members[key] = replace(current, alert_sent_at=sent_at, alerted=alerted)
            return True

    def accept_invite(self, account_id: str, member_id: str, invite_hash: str) -> Member | None:
        now = int(time.time())
        with self._lock:
            member = self.members.get((account_id, member_id))
            if member is None or member.invite_hash != invite_hash or member.invite_expires <= now:
                return None
            member = replace(member, invite_hash=None, invite_expires=0, joined_at=member.joined_at or now)
            self.members[account_id, member_id] = member
            return member

    def remove_member(self, account_id: str, member_id: str) -> None:
        with self._lock:
            self.members.pop((account_id, member_id), None)
            self.notify.pop((account_id, member_id), None)
            self.devices = {k: v for k, v in self.devices.items() if k[:2] != (account_id, member_id)}
            self.family_sessions = {
                k: v for k, v in self.family_sessions.items() if k[0] != account_id or v[0] != member_id
            }

    def put_family_session(self, account_id: str, member_id: str, token_hash: str, seconds: int) -> None:
        with self._lock:
            self.family_sessions[account_id, token_hash] = (member_id, time.time() + seconds)

    def family_session_member(self, account_id: str, token_hash: str) -> str | None:
        with self._lock:
            member_id, expires = self.family_sessions.get((account_id, token_hash), (None, 0))
            return member_id if expires > time.time() else None

    def delete_family_session(self, account_id: str, token_hash: str) -> None:
        with self._lock:
            self.family_sessions.pop((account_id, token_hash), None)

    def get_task(self, account_id: str, finding_id: str) -> Task | None:
        with self._lock:
            return self.tasks.get((account_id, finding_id))

    def list_tasks(self, account_id: str) -> list[Task]:
        with self._lock:
            return [t for (owner, _), t in self.tasks.items() if owner == account_id]

    def put_task(self, task: Task, expected_version: int) -> bool:
        with self._lock:
            current = self.tasks.get((task.account_id, task.finding_id))
            if (current.version if current else 0) != expected_version:
                return False
            self.tasks[task.account_id, task.finding_id] = task
            return True

    def count_invite_email(self, account_id: str, day: str) -> int:
        with self._lock:
            self.invite_emails[account_id, day] = self.invite_emails.get((account_id, day), 0) + 1
            return self.invite_emails[account_id, day]

    def get_notify(self, account_id: str, person: str) -> NotifySettings | None:
        with self._lock:
            return copy.deepcopy(self.notify.get((account_id, person)))

    def put_notify(self, settings: NotifySettings) -> bool:
        key = settings.account_id, settings.person
        with self._lock:
            current = self.notify.get(key)
            if (current.version if current else 0) != settings.version:
                return False
            self.notify[key] = copy.deepcopy(replace(settings, version=settings.version + 1))
            return True

    def put_device(self, device: Device) -> None:
        with self._lock:
            self.devices[device.account_id, device.person, device.id] = device

    def list_devices(self, account_id: str, person: str) -> list[Device]:
        with self._lock:
            found = [d for k, d in self.devices.items() if k[:2] == (account_id, person)]
        return sorted(found, key=lambda d: d.added_at)

    def delete_device(self, account_id: str, person: str, device_id: str) -> None:
        with self._lock:
            self.devices.pop((account_id, person, device_id), None)

    def push_key(self, new: Callable[[], str]) -> str:
        with self._lock:
            self.saved_push_key = self.saved_push_key or new()
            return self.saved_push_key

    def put_sign_in_code(self, code_hash: str, people: list[tuple[str, str]], seconds: int) -> None:
        with self._lock:
            self.sign_in_codes[code_hash] = (people, time.time() + seconds)

    def use_sign_in_code(self, code_hash: str) -> list[tuple[str, str]]:
        with self._lock:
            people, until = self.sign_in_codes.pop(code_hash, ([], 0))
            return people if until > time.time() else []

    def delete_account(self, account_id: str) -> None:
        with self._lock:
            self.notify = {k: v for k, v in self.notify.items() if k[0] != account_id}
            self.devices = {k: v for k, v in self.devices.items() if k[0] != account_id}
            self.sign_in_codes = {k: v for k, v in self.sign_in_codes.items() if account_id not in dict(v[0])}
            self.pending.pop(account_id, None)
            self.linked.pop(account_id, None)
            self.locks.pop(account_id, None)
            self.alerts.pop(account_id, None)
            self.sessions = {k: v for k, v in self.sessions.items() if k[0] != account_id}
            self.routes = {k: v for k, v in self.routes.items() if k[0] != account_id}
            self.watches = {k: v for k, v in self.watches.items() if k[0] != account_id}
            self.cameras = {k: v for k, v in self.cameras.items() if k[0] != account_id}
            self.members = {k: v for k, v in self.members.items() if k[0] != account_id}
            self.family_sessions = {k: v for k, v in self.family_sessions.items() if k[0] != account_id}
            self.tasks = {k: v for k, v in self.tasks.items() if k[0] != account_id}
            self.invite_emails = {k: v for k, v in self.invite_emails.items() if k[0] != account_id}
            self.findings = {k: v for k, v in self.findings.items() if k[0] != account_id}
            self.lessons = {k: v for k, v in self.lessons.items() if k[0] != account_id}

    def unlink(self, account_id: str) -> TokenRecord | None:
        with self._lock:
            self.pending.pop(account_id, None)
            return self.linked.pop(account_id, None)

    def put_deletion(self, entry: Deletion) -> None:
        with self._lock:
            self.deletions[entry.reference] = entry

    def get_deletion(self, reference: str) -> Deletion | None:
        with self._lock:
            return self.deletions.get(reference)


# ── DynamoDB store ─────────────────────────────────────────────────────────


def _pk(account_id: str) -> str:
    return f"ACCOUNT#{account_id}"


class DynamoStore:
    def __init__(self, table_name: str, table=None) -> None:
        if table is None:
            import boto3

            table = boto3.resource("dynamodb").Table(table_name)
        self.table = table
        from boto3.dynamodb.conditions import Attr, Key

        self._Attr, self._Key = Attr, Key
        from botocore.exceptions import ClientError

        self._ClientError = ClientError

    def _conditional_failed(self, exc: Exception) -> bool:
        return (
            isinstance(exc, self._ClientError)
            and exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
        )

    @staticmethod
    def _to_record(item: dict) -> TokenRecord:
        return TokenRecord(
            account_id=item["account_id"],
            access_token=item["access_token"],
            refresh_token=item["refresh_token"],
            expires_at=int(item["expires_at"]),
            updated_at=int(item["updated_at"]),
            account_identifier=item.get("account_identifier", "ClearPath account"),
        )

    def put_pending(self, record: TokenRecord) -> None:
        self.table.put_item(
            Item={
                "PK": _pk(record.account_id),
                "SK": "PENDING",
                "status": "pending",
                "ttl": int(time.time()) + PENDING_TTL_SECONDS,
                **asdict(record),
            }
        )

    def _query_status(self, status: str) -> list[dict]:
        items, kwargs = [], {"IndexName": "StatusIndex", "KeyConditionExpression": self._Key("status").eq(status)}
        while True:
            page = self.table.query(**kwargs)
            items.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def list_pending(self) -> list[TokenRecord]:
        # TTL deletion is lazy, so filter expired items ourselves.
        now = int(time.time())
        return [self._to_record(i) for i in self._query_status("pending") if int(i.get("ttl", 0)) > now]

    def promote_pending(self, account_id: str) -> TokenRecord | None:
        try:
            old = self.table.delete_item(
                Key={"PK": _pk(account_id), "SK": "PENDING"},
                ConditionExpression=self._Attr("ttl").gt(int(time.time())),
                ReturnValues="ALL_OLD",
            ).get("Attributes")
        except Exception as exc:
            if self._conditional_failed(exc):
                return None
            raise
        if not old:
            return None
        record = self._to_record(old)
        self.table.put_item(Item={"PK": _pk(account_id), "SK": "TOKEN", "status": "linked", **asdict(record)})
        return record

    def get_linked(self, account_id: str) -> TokenRecord | None:
        item = self.table.get_item(Key={"PK": _pk(account_id), "SK": "TOKEN"}, ConsistentRead=True).get("Item")
        return self._to_record(item) if item else None

    def list_linked(self) -> list[TokenRecord]:
        return [self._to_record(i) for i in self._query_status("linked")]

    def replace_linked(self, record: TokenRecord, expected_refresh_token: str) -> bool:
        try:
            self.table.put_item(
                Item={"PK": _pk(record.account_id), "SK": "TOKEN", "status": "linked", **asdict(record)},
                ConditionExpression=self._Attr("refresh_token").eq(expected_refresh_token),
            )
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def acquire_refresh_lock(self, account_id: str, lease_seconds: int) -> str | None:
        owner, now = uuid.uuid4().hex, int(time.time())
        try:
            self.table.put_item(
                Item={
                    "PK": _pk(account_id),
                    "SK": "REFRESH_LOCK",
                    "owner": owner,
                    "lease_until": now + lease_seconds,
                    "ttl": now + lease_seconds + 3600,
                },
                ConditionExpression=self._Attr("PK").not_exists() | self._Attr("lease_until").lt(now),
            )
            return owner
        except Exception as exc:
            if self._conditional_failed(exc):
                return None
            raise

    def release_refresh_lock(self, account_id: str, owner: str) -> None:
        try:
            self.table.delete_item(
                Key={"PK": _pk(account_id), "SK": "REFRESH_LOCK"},
                ConditionExpression=self._Attr("owner").eq(owner),
            )
        except Exception as exc:
            if not self._conditional_failed(exc):
                raise

    def mark_webhook_seen(self, request_id: str) -> bool:
        try:
            self.table.put_item(
                Item={"PK": f"WEBHOOK#{request_id}", "SK": "SEEN", "ttl": int(time.time()) + WEBHOOK_TTL_SECONDS},
                ConditionExpression=self._Attr("PK").not_exists(),
            )
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def unmark_webhook_seen(self, request_id: str) -> None:
        self.table.delete_item(Key={"PK": f"WEBHOOK#{request_id}", "SK": "SEEN"})

    def put_session(self, account_id: str, token_hash: str, seconds: int) -> None:
        self.table.put_item(
            Item={"PK": _pk(account_id), "SK": f"SESSION#{token_hash}", "ttl": int(time.time()) + seconds}
        )

    def has_session(self, account_id: str, token_hash: str) -> bool:
        key = {"PK": _pk(account_id), "SK": f"SESSION#{token_hash}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return bool(item) and int(item["ttl"]) > time.time()

    def delete_session(self, account_id: str, token_hash: str) -> None:
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"SESSION#{token_hash}"})

    @staticmethod
    def _to_route(item: dict) -> WalkingRoute:
        return WalkingRoute(
            account_id=item["account_id"],
            camera=item["camera"],
            taken_ms=int(item["taken_ms"]),
            points=[(x, y) for x, y in json.loads(item["points"])],
            updated_at=int(item["updated_at"]),
            also_clear=[int(ms) for ms in item.get("also_clear", [])],
            route_id=item.get("route_id", FIRST_ROUTE),
            name=item.get("name", ""),
            created_ms=int(item.get("created_ms", 0)),
            first_saved_at=int(item.get("first_saved_at", 0)),
        )

    def put_route(self, route: WalkingRoute) -> WalkingRoute | None:
        # Points are saved as JSON because DynamoDB's client doesn't accept floats.
        item = {**asdict(route), "points": json.dumps(route.points)}
        old = self.table.put_item(
            Item={"PK": _pk(route.account_id), "SK": f"ROUTE#{route.key}", **item}, ReturnValues="ALL_OLD"
        ).get("Attributes")
        return self._to_route(old) if old else None

    def list_routes(self, account_id: str) -> list[WalkingRoute]:
        return sorted((self._to_route(i) for i in self._query(account_id, "ROUTE#")), key=_route_order)

    def remove_route(self, account_id: str, camera: str, route_id: str) -> None:
        key = route_key(camera, route_id)
        for name in ("ROUTE", "WATCH"):
            self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"{name}#{key}"})

    @staticmethod
    def _to_camera(item: dict) -> Camera:
        return Camera(item["account_id"], item["camera"], item["name"], bool(item["off"]))

    def put_camera(self, camera: Camera) -> None:
        self.table.put_item(
            Item={"PK": _pk(camera.account_id), "SK": f"CAMERA#{camera.camera}", **asdict(camera)}
        )

    def get_camera(self, account_id: str, camera: str) -> Camera | None:
        key = {"PK": _pk(account_id), "SK": f"CAMERA#{camera}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return self._to_camera(item) if item else None

    def list_cameras(self, account_id: str) -> list[Camera]:
        return [self._to_camera(i) for i in self._query(account_id, "CAMERA#")]

    def get_watch(self, account_id: str, camera: str, route_id: str = FIRST_ROUTE) -> RouteWatch | None:
        key = {"PK": _pk(account_id), "SK": f"WATCH#{route_key(camera, route_id)}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not item:
            return None
        data = json.loads(item["data"])
        things = [WatchedThing(**{**t, "shift": tuple(t["shift"])}) for t in data.pop("things")]
        return RouteWatch(**data, things=things)

    def put_watch(self, watch: RouteWatch, expected_version: int) -> bool:
        # One JSON field, like a route's points. Only the version is needed on its own.
        item = {
            "PK": _pk(watch.account_id),
            "SK": f"WATCH#{watch.key}",
            "version": watch.version,
            "data": json.dumps(asdict(watch)),
        }
        unchanged = self._Attr("version").eq(expected_version) if expected_version else self._Attr("PK").not_exists()
        try:
            self.table.put_item(Item=item, ConditionExpression=unchanged)
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def get_alerts(self, account_id: str) -> AlertSettings | None:
        item = self.table.get_item(Key={"PK": _pk(account_id), "SK": "ALERTS"}, ConsistentRead=True).get("Item")
        return AlertSettings(**json.loads(item["data"])) if item else None

    def put_alerts(self, settings: AlertSettings) -> bool:
        new = replace(settings, version=settings.version + 1)
        item = {
            "PK": _pk(new.account_id),
            "SK": "ALERTS",
            "version": new.version,
            "data": json.dumps(asdict(new)),
        }
        # An existing version must still be there, so this can't bring back a deleted account.
        unchanged = self._Attr("version").eq(settings.version) if settings.version else self._Attr("PK").not_exists()
        try:
            self.table.put_item(Item=item, ConditionExpression=unchanged)
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def put_finding(self, finding: Finding) -> None:
        item = {
            "PK": _pk(finding.account_id),
            "SK": f"FINDING#{finding.id}",
            **asdict(finding),
            "box": json.dumps(finding.box),
            "ttl": finding.expires_at,
        }
        still_open = self._Attr("ended_ms").eq(0) & self._Attr("seen_ms").lte(finding.seen_ms)
        try:
            self.table.put_item(Item=item, ConditionExpression=self._Attr("PK").not_exists() | still_open)
        except Exception as exc:
            if not self._conditional_failed(exc):
                raise

    def end_finding(self, account_id: str, finding_id: str, ended_ms: int, ended: str) -> bool:
        try:
            self.table.update_item(
                Key={"PK": _pk(account_id), "SK": f"FINDING#{finding_id}"},
                UpdateExpression="SET ended_ms = :ms, ended = :how, #ttl = :ttl",
                ExpressionAttributeNames={"#ttl": "ttl"},
                ExpressionAttributeValues={
                    ":ms": ended_ms,
                    ":how": ended,
                    ":ttl": ended_ms // 1000 + FINDING_DAYS * 24 * 60 * 60,
                },
                # Also false for an item that isn't there, so this never brings back deleted data.
                ConditionExpression=self._Attr("ended_ms").eq(0),
            )
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    @staticmethod
    def _to_finding(item: dict) -> Finding:
        times = {name: int(item[name]) for name in ("first_ms", "flagged_ms", "seen_ms", "ended_ms")}
        return Finding(
            item["account_id"],
            item["id"],
            item["camera"],
            box=json.loads(item["box"]),
            ended=item["ended"],
            route_id=item.get("route_id", FIRST_ROUTE),
            name=item.get("name"),
            look=item.get("look", ""),
            **times,
        )

    def get_finding(self, account_id: str, finding_id: str) -> Finding | None:
        key = {"PK": _pk(account_id), "SK": f"FINDING#{finding_id}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        found = self._to_finding(item) if item else None
        return found if found and found.expires_at > time.time() else None  # TTL deletion is lazy

    def list_findings(self, account_id: str) -> list[Finding]:
        condition = self._Key("PK").eq(_pk(account_id)) & self._Key("SK").begins_with("FINDING#")
        kwargs = {"KeyConditionExpression": condition, "ConsistentRead": True, "ScanIndexForward": False}
        findings: list[Finding] = []
        while True:
            page = self.table.query(**kwargs)
            findings.extend(self._to_finding(i) for i in page["Items"])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return [f for f in findings if f.expires_at > time.time()]

    def change_finding(self, account_id: str, finding_id: str, **changes) -> Finding | None:
        try:
            item = self.table.update_item(
                Key={"PK": _pk(account_id), "SK": f"FINDING#{finding_id}"},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in changes),
                ExpressionAttributeNames={f"#{k}": k for k in changes},
                ExpressionAttributeValues={f":{k}": v for k, v in changes.items()},
                ConditionExpression=self._Attr("PK").exists(),  # never bring back deleted data
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except Exception as exc:
            if self._conditional_failed(exc):
                return None
            raise
        return self._to_finding(item)

    def put_lesson(self, lesson: Lesson) -> None:
        item = {**asdict(lesson), "box": json.dumps(lesson.box)}
        self.table.put_item(Item={"PK": _pk(lesson.account_id), "SK": f"LESSON#{lesson.id}", **item})

    def list_lessons(self, account_id: str) -> list[Lesson]:
        items = self._query(account_id, "LESSON#")
        lessons = [
            Lesson(
                i["account_id"], i["id"], i["kind"], int(i["at_ms"]), i["camera"], json.loads(i["box"]), i["look"], i["name"]
            )
            for i in items
        ]
        return sorted(lessons, key=_lesson_order)

    def delete_lesson(self, account_id: str, lesson_id: str) -> None:
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"LESSON#{lesson_id}"})

    def _query(self, account_id: str, prefix: str) -> list[dict]:
        condition = self._Key("PK").eq(_pk(account_id)) & self._Key("SK").begins_with(prefix)
        items, kwargs = [], {"KeyConditionExpression": condition, "ConsistentRead": True}
        while True:
            page = self.table.query(**kwargs)
            items.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    @staticmethod
    def _to_member(item: dict) -> Member:
        return Member(
            account_id=item["account_id"],
            member_id=item["member_id"],
            name=item["name"],
            home_name=item["home_name"],
            cameras=list(item["cameras"]),
            pictures=bool(item["pictures"]),
            created_at=int(item["created_at"]),
            email=item.get("email"),
            joined_at=int(item["joined_at"]),
            invite_hash=item.get("invite_hash"),
            invite_expires=int(item["invite_expires"]),
            alert_days=int(item["alert_days"]),
            alert_confirmed=item.get("alert_confirmed"),
            alert_key=item.get("alert_key"),
            alert_sent_at=int(item["alert_sent_at"]),
            alerted={camera: int(ms) for camera, ms in item["alerted"].items()},
        )

    def add_member(self, member: Member) -> None:
        self.table.put_item(
            Item={"PK": _pk(member.account_id), "SK": f"MEMBER#{member.member_id}", **asdict(member)}
        )

    def get_member(self, account_id: str, member_id: str) -> Member | None:
        key = {"PK": _pk(account_id), "SK": f"MEMBER#{member_id}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return self._to_member(item) if item else None

    def list_members(self, account_id: str) -> list[Member]:
        return sorted((self._to_member(i) for i in self._query(account_id, "MEMBER#")), key=_member_order)

    def _change_member(self, account_id: str, member_id: str, changes: dict, condition) -> Member | None:
        try:
            item = self.table.update_item(
                Key={"PK": _pk(account_id), "SK": f"MEMBER#{member_id}"},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in changes),
                ExpressionAttributeNames={f"#{k}": k for k in changes},
                ExpressionAttributeValues={f":{k}": v for k, v in changes.items()},
                ConditionExpression=condition,
                ReturnValues="ALL_NEW",
            )["Attributes"]
        except Exception as exc:
            if self._conditional_failed(exc):
                return None
            raise
        return self._to_member(item)

    def update_member(self, account_id: str, member_id: str, **changes) -> Member | None:
        # The condition matters: without it, changing someone who was just removed would add them back.
        return self._change_member(account_id, member_id, changes, self._Attr("PK").exists())

    def claim_family_alert(self, member: Member, sent_at: int, alerted: dict[str, int]) -> bool:
        changes = {"alert_sent_at": sent_at, "alerted": alerted}
        first = self._Attr("alert_sent_at").eq(member.alert_sent_at)
        return self._change_member(member.account_id, member.member_id, changes, first) is not None

    def accept_invite(self, account_id: str, member_id: str, invite_hash: str) -> Member | None:
        now = int(time.time())
        member = self.get_member(account_id, member_id)
        if member is None:
            return None
        changes = {"invite_hash": None, "invite_expires": 0, "joined_at": member.joined_at or now}
        valid = self._Attr("invite_hash").eq(invite_hash) & self._Attr("invite_expires").gt(now)
        return self._change_member(account_id, member_id, changes, valid)

    def remove_member(self, account_id: str, member_id: str) -> None:
        # The member goes first: from then on their sessions are worthless, even if the rest fails.
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"MEMBER#{member_id}"})
        for item in self._query(account_id, "FSESSION#"):
            if item["member_id"] == member_id:
                self.table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"NOTIFY#{member_id}"})
        for device in self.list_devices(account_id, member_id):
            self.delete_device(account_id, member_id, device.id)

    def put_family_session(self, account_id: str, member_id: str, token_hash: str, seconds: int) -> None:
        self.table.put_item(
            Item={
                "PK": _pk(account_id),
                "SK": f"FSESSION#{token_hash}",
                "member_id": member_id,
                "ttl": int(time.time()) + seconds,
            }
        )

    def family_session_member(self, account_id: str, token_hash: str) -> str | None:
        key = {"PK": _pk(account_id), "SK": f"FSESSION#{token_hash}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return item["member_id"] if item and int(item["ttl"]) > time.time() else None

    def delete_family_session(self, account_id: str, token_hash: str) -> None:
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"FSESSION#{token_hash}"})

    @staticmethod
    def _to_task(item: dict) -> Task:
        return Task(
            account_id=item["account_id"],
            finding_id=item["finding_id"],
            state=item["state"],
            by=item["by"],
            at_ms=int(item["at_ms"]),
            expires_at=int(item["ttl"]),
            version=int(item["version"]),
        )

    def get_task(self, account_id: str, finding_id: str) -> Task | None:
        key = {"PK": _pk(account_id), "SK": f"TASK#{finding_id}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return self._to_task(item) if item else None

    def list_tasks(self, account_id: str) -> list[Task]:
        return [self._to_task(i) for i in self._query(account_id, "TASK#")]

    def put_task(self, task: Task, expected_version: int) -> bool:
        item = {"PK": _pk(task.account_id), "SK": f"TASK#{task.finding_id}", **asdict(task)}
        item["ttl"] = item.pop("expires_at")
        unchanged = self._Attr("version").eq(expected_version) if expected_version else self._Attr("PK").not_exists()
        try:
            self.table.put_item(Item=item, ConditionExpression=unchanged)
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def count_invite_email(self, account_id: str, day: str) -> int:
        result = self.table.update_item(
            Key={"PK": _pk(account_id), "SK": f"INVITES#{day}"},
            UpdateExpression="ADD #n :one SET #t = :ttl",
            ExpressionAttributeNames={"#n": "sent", "#t": "ttl"},
            ExpressionAttributeValues={":one": 1, ":ttl": int(time.time()) + 2 * 24 * 60 * 60},
            ReturnValues="UPDATED_NEW",
        )
        return int(result["Attributes"]["sent"])

    def get_notify(self, account_id: str, person: str) -> NotifySettings | None:
        key = {"PK": _pk(account_id), "SK": f"NOTIFY#{person}"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        return NotifySettings(**json.loads(item["data"])) if item else None

    def put_notify(self, settings: NotifySettings) -> bool:
        new = replace(settings, version=settings.version + 1)
        item = {
            "PK": _pk(new.account_id),
            "SK": f"NOTIFY#{new.person}",
            "version": new.version,
            "data": json.dumps(asdict(new)),
        }
        # As in put_alerts: this can't bring back someone who was removed.
        unchanged = self._Attr("version").eq(settings.version) if settings.version else self._Attr("PK").not_exists()
        try:
            self.table.put_item(Item=item, ConditionExpression=unchanged)
            return True
        except Exception as exc:
            if self._conditional_failed(exc):
                return False
            raise

    def put_device(self, device: Device) -> None:
        self.table.put_item(
            Item={"PK": _pk(device.account_id), "SK": f"DEVICE#{device.person}#{device.id}", **asdict(device)}
        )

    def list_devices(self, account_id: str, person: str) -> list[Device]:
        names = [f.name for f in fields(Device)]
        found = [
            Device(**{n: int(i[n]) if n == "added_at" else i[n] for n in names})
            for i in self._query(account_id, f"DEVICE#{person}#")
        ]
        return sorted(found, key=lambda d: d.added_at)

    def delete_device(self, account_id: str, person: str, device_id: str) -> None:
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": f"DEVICE#{person}#{device_id}"})

    def push_key(self, new: Callable[[], str]) -> str:
        key = {"PK": "APP", "SK": "PUSH_KEY"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if item is None:
            try:
                item = {**key, "private_key": new()}
                self.table.put_item(Item=item, ConditionExpression=self._Attr("PK").not_exists())
            except Exception as exc:
                if not self._conditional_failed(exc):
                    raise
                item = self.table.get_item(Key=key, ConsistentRead=True)["Item"]  # another Lambda was first
        return item["private_key"]

    def put_sign_in_code(self, code_hash: str, people: list[tuple[str, str]], seconds: int) -> None:
        ttl = int(time.time()) + seconds
        # The pointers go first, so there's never a code that deleting an account would miss.
        for account_id, _ in people:
            self.table.put_item(Item={"PK": _pk(account_id), "SK": f"CODE#{code_hash}", "ttl": ttl})
        item = {"PK": f"CODE#{code_hash}", "SK": "SIGN_IN", "people": [list(p) for p in people], "ttl": ttl}
        self.table.put_item(Item=item)

    def use_sign_in_code(self, code_hash: str) -> list[tuple[str, str]]:
        old = self.table.delete_item(
            Key={"PK": f"CODE#{code_hash}", "SK": "SIGN_IN"}, ReturnValues="ALL_OLD"
        ).get("Attributes")
        return [(a, p) for a, p in old["people"]] if old and int(old["ttl"]) > time.time() else []

    def delete_account(self, account_id: str) -> None:
        """Delete every item stored for this Ring account."""
        kwargs = {"KeyConditionExpression": self._Key("PK").eq(_pk(account_id)), "ProjectionExpression": "PK, SK"}
        kwargs["ConsistentRead"] = True  # so nothing saved a moment ago is missed
        while True:
            page = self.table.query(**kwargs)
            with self.table.batch_writer() as batch:
                for item in page.get("Items", []):
                    batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
                    if item["SK"].startswith("CODE#"):
                        batch.delete_item(Key={"PK": item["SK"], "SK": "SIGN_IN"})
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def unlink(self, account_id: str) -> TokenRecord | None:
        self.table.delete_item(Key={"PK": _pk(account_id), "SK": "PENDING"})
        old = self.table.delete_item(Key={"PK": _pk(account_id), "SK": "TOKEN"}, ReturnValues="ALL_OLD")
        return self._to_record(old["Attributes"]) if old.get("Attributes") else None

    def put_deletion(self, entry: Deletion) -> None:
        self.table.put_item(
            Item={
                "PK": f"DELETION#{entry.reference}",
                "SK": "AUDIT",
                "ttl": entry.requested_at + DELETION_TTL_SECONDS,
                **asdict(entry),
            }
        )

    def get_deletion(self, reference: str) -> Deletion | None:
        key = {"PK": f"DELETION#{reference}", "SK": "AUDIT"}
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not item:
            return None
        return Deletion(
            reference=item["reference"],
            account_hash=item["account_hash"],
            source=item["source"],
            requested_at=int(item["requested_at"]),
            completed_at=int(item["completed_at"]),
        )
