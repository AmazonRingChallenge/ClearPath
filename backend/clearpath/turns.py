"""Clock times where people live, and family taking turns with a possible obstruction.

The resident can have family told one after another instead of all at once. The first person
hears right away. If nobody says they'll take care of it, the next one hears after the hours
the resident chose, and so on. Nights don't count, so nobody loses their turn while asleep.

Whose turn it is follows from the clock alone. Nothing is stored, so nothing can get stuck.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .family import task_view
from .i18n import t
from .store import RESIDENT_ID, Member, RouteWatch, Store, WatchedThing

DEFAULT_ZONE = "America/New_York"
MORNING, NIGHT = 8, 21  # hours; outside them, alerts reach phones only if the person chose that
TURN_HOURS = (2, 4, 8)


def is_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (KeyError, ValueError, OSError):
        return False


def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name if is_zone(name) else DEFAULT_ZONE)


def local(seconds: int, zone: str) -> datetime:
    return datetime.fromtimestamp(seconds, _zone(zone))


def clock(seconds: int, zone: str) -> str:
    """7:05 PM"""
    moment = local(seconds, zone)
    time = f"{moment:%I:%M}".lstrip("0")
    return t("{time} AM", time=time) if moment.hour < 12 else t("{time} PM", time=time)


def is_night(seconds: int, zone: str) -> bool:
    return not MORNING <= local(seconds, zone).hour < NIGHT


def waking_seconds(start: int, end: int, zone: str) -> int:
    """How much of the time between two moments was not night."""
    total, day, last = 0, local(start, zone).date(), local(end, zone).date()
    while day <= last:
        morning, night = (int(datetime.combine(day, time(h), _zone(zone)).timestamp()) for h in (MORNING, NIGHT))
        total += max(0, min(end, night) - max(start, morning))
        day += timedelta(days=1)
    return total


def wants_email(member: Member) -> bool:
    return bool(member.joined_at and member.alert_days and member.email and member.alert_confirmed == member.email)


def hears(store: Store, member: Member) -> bool:
    """Whether they get alerts at all, by email or on a device. Someone who doesn't has no turn."""
    if not member.joined_at:
        return False
    if wants_email(member):
        return True
    settings = store.get_notify(member.account_id, member.member_id)
    return bool(settings and settings.alerts and store.list_devices(member.account_id, member.member_id))


def in_order(members: list[Member], order: list[str]) -> list[Member]:
    place = {member_id: i for i, member_id in enumerate(order)}
    return sorted(members, key=lambda m: place.get(m.member_id, len(place)))


class Turns:
    def __init__(self, store: Store, account_id: str, now: int) -> None:
        settings = store.get_notify(account_id, RESIDENT_ID)
        self.now = now
        self.hours = settings.turn_hours if settings else 0
        self.zone = settings.zone if settings else DEFAULT_ZONE
        members = store.list_members(account_id)
        self.ids = {m.member_id for m in members}
        self.order = in_order([m for m in members if hears(store, m)], settings.turn_order) if self.hours else []
        self.findings = {f.id: f for f in store.list_findings(account_id)} if members else {}
        self.tasks = {t.finding_id: t for t in store.list_tasks(account_id)} if members else {}

    def _place(self, member: Member, camera: str) -> int:
        """How many people hear about this camera before them."""
        others = [m.member_id for m in self.order if camera in m.cameras]
        return others.index(member.member_id) if member.member_id in others else len(others)

    def reached(self, member: Member, watch: RouteWatch, thing: WatchedThing) -> bool:
        """Whether they should hear about this now: nobody is taking care of it, and it's their turn."""
        finding = self.findings.get(watch.finding_id(thing))
        if finding and task_view(finding, self.tasks.get(finding.id), self.ids).state != "open":
            return False
        if not self.hours:
            return True
        waited = waking_seconds(thing.flagged_ms // 1000, self.now, self.zone)
        return waited >= self._place(member, watch.camera) * self.hours * 3600

    def passed_on(self, member: Member, watches: list[RouteWatch]) -> bool:
        """Whether someone else was told before them."""
        return bool(self.hours) and any(self._place(member, w.camera) for w in watches if w.camera in member.cameras)
