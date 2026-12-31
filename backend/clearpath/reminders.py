"""Notifications on phones, the bedtime check, the weekly summary, and family taking turns.

Two things start this: a picture that was just checked (after_check), and a timer that runs
every 15 minutes (for_home), for what depends on the clock and for what failed before. Messages to
one person go one at a time, and are written down once they were sent (alerts.py says why).

Ring's design guide asks for at most one routine email or text a day, with a choice of what to
get and how often. Something on the route is not routine, and an earlier false alarm must not hold
back a real one, so phones hear right away. For each person, and only if they turned it on:

  possible obstruction   a notification for each new thing. At night only if they chose that too;
                         otherwise it waits until morning. By email at most once a day (alerts.py)
  camera moved           once each time it moves, at most one a day, and not at night. Only to the
                         resident, who can update the route
  bedtime check          one a day, at the time they chose
  weekly summary         Sunday evening. By email if they confirmed an address, and then it is
                         that day's only email: it waits if an alert was emailed the same day,
                         and alerts by email wait until the next day.

No message says a route is safe. ClearPath only knows what the newest picture showed.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from statistics import median
from urllib.parse import urlencode

from . import metrics
from .alerts import DAY_SECONDS, ObstructionAlerts, email_link, news, roughly, sending
from .emails import Email, EmailSender, compose
from .family import RESIDENT, pack, task_view
from .i18n import later, speaking, t
from .places import Places
from .push import Notification, PushSender, Result
from .store import RESIDENT_ID, Device, Member, NotifySettings, RouteWatch, Store, WalkingRoute
from .things import THINGS, looks_like, phrase
from .turns import Turns, clock, is_night, local, wants_email

log = logging.getLogger(__name__)

BEDTIME_WINDOW = 90  # minutes; after that it's too late to be useful
# Things flagged closer together than this share a notification.
ALERT_GAP_SECONDS = 10 * 60
FRESH_SECONDS = 6 * 60 * 60  # how old a picture the bedtime check may still go by
# Someone sitting in front of the camera hides the view too, so wait until it has lasted.
MOVED_PICTURES, MOVED_FOR_MS = 3, 30 * 60 * 1000
WEEKLY_HOUR = 18
# How long to keep trying a device that didn't get a notification the others did.
UNDELIVERED_SECONDS = 60 * 60
SUNDAY = 6
WEEKDAYS = (
    later("Monday"),
    later("Tuesday"),
    later("Wednesday"),
    later("Thursday"),
    later("Friday"),
    later("Saturday"),
    later("Sunday"),
)


@dataclass(frozen=True)
class Person:
    """Someone who can get messages: the resident, or a member who joined."""

    account_id: str
    member: Member | None = None

    @property
    def id(self) -> str:
        return self.member.member_id if self.member else RESIDENT_ID

    @property
    def route(self) -> str:
        return t("{home}'s walking route", home=self.member.home_name) if self.member else t("your walking route")

    @property
    def page(self) -> str:
        return f"/shared#{self.member.member_id}" if self.member else "/"

    @property
    def query(self) -> str:
        """For addresses under /shared, where one person may help in several homes."""
        return f"?home={self.member.member_id}" if self.member else ""

    def sees(self, camera: str) -> bool:
        return self.member is None or camera in self.member.cameras


def people(store: Store, account_id: str) -> list[Person]:
    return [Person(account_id), *(Person(account_id, m) for m in store.list_members(account_id) if m.joined_at)]


# ── What the messages say ──────────────────────────────────────────────────


def alert_note(person: Person, things: list, places: list[str], turn_passed: bool) -> Notification:
    longest = roughly(max(t.seen_ms - t.first_ms for t in things))
    if len(things) == 1:
        found = t("Something new has been in the same spot for {time}.", time=longest)
        found += f" {looks_like(things[0].name)}" if things[0].name else ""
    else:
        found = t("{count} new things are on the route. The first has been there for {time}.", count=len(things), time=longest)
    if places:
        found += " " + t("Where: {place}.", place="; ".join(places))
    if turn_passed:
        found += " " + t("Nobody has said they'll take care of it yet.")
    if person.member:
        title = t("Possible obstruction at {home}'s home", home=person.member.home_name)
    else:
        title = t("Possible obstruction on your walking route")
    # Its own tag, so it doesn't replace an earlier one about something else that may still be there.
    return Notification(title, found, person.page, f"alert-{person.id}-{max(t.flagged_ms for t in things)}")


def camera_moved(watch: RouteWatch) -> bool:
    lasted = watch.last_ms - watch.problem_since_ms >= MOVED_FOR_MS
    return watch.problem == "moved" and watch.problem_count >= MOVED_PICTURES and lasted


def moved_time(watch: RouteWatch) -> str:
    """Stays the same until the route could be checked again or was marked again."""
    return f"{watch.route_version} {watch.checked_ms}"


def moved_note(person: Person, watch: RouteWatch, where: str) -> Notification:
    text = t("ClearPath can't check your walking route until it's updated. Tap to see it in the new picture.")
    if where:
        text += " " + t("Where: {place}.", place=where)
    page = "/routes#" + urlencode({"camera": watch.camera, "route": watch.route_id, "update": 1})
    return Notification(t("Your camera may have moved"), text, page, f"moved-{person.id}")


def bedtime_note(
    person: Person, watches: Sequence[tuple[WalkingRoute, RouteWatch | None]], places: Places, zone: str, now: int
) -> Notification:
    """`watches` has one entry for each route, with None if no picture has been compared with it yet."""

    def at(watch: RouteWatch) -> str:
        where = places.where(watch.camera, watch.route_id)
        return f" ({where})" if where else ""

    def seen(ms: int) -> str:
        # When the camera last saw movement says when someone was up. Family doesn't need to know that.
        if person.member:
            return t("a picture from the last few hours")
        return t("the newest usable picture, from {time}", time=clock(ms // 1000, zone))

    def note(title: str, body: str) -> Notification:
        return Notification(title, body, person.page, f"bedtime-{person.id}")

    known = [w for _, w in watches if w]
    flagged = [w for w in known if any(x.flagged_ms for x in w.things)]
    if flagged:
        named = [phrase(x.name) for x in flagged[0].things if x.flagged_ms and x.name in THINGS]
        route = f"{person.route}{at(flagged[0])}"
        if named:
            text = t(
                "Before the lights go out: a possible obstruction, maybe {thing}, on {route} hasn't been cleared yet.",
                thing=named[0],
                route=route,
            )
        else:
            text = t("Before the lights go out: a possible obstruction on {route} hasn't been cleared yet.", route=route)
        return note(t("Something may still be in the way"), text)
    recent = [w for w in known if w.checked_ms / 1000 > now - FRESH_SECONDS and w.problem != "moved"]
    for watch in recent:
        if any(x.seen_ms == watch.checked_ms for x in watch.things):
            return note(
                t("Have a look before the lights go out"),
                t(
                    "There's something new on {route} in {picture}. It may only be someone walking by.",
                    route=f"{person.route}{at(watch)}",
                    picture=seen(watch.checked_ms),
                ),
            )
    if watches and len(recent) == len(watches):
        picture = seen(min(w.checked_ms for w in recent))
        if len(recent) == 1:
            text = t("That's {route} in {picture}.", route=person.route, picture=picture)
        else:
            text = t("That's {route} in {picture} or later.", route=person.route, picture=picture)
        miss = t("ClearPath can miss things, so it's still worth a look.")
        return note(t("Nothing new was seen on the route"), f"{text} {miss}")
    return note(
        t("No recent picture of the route"),
        t("ClearPath can't say how {route} looks tonight. Please have a look before the lights go out.", route=person.route),
    )


@dataclass(frozen=True)
class Week:
    headline: str
    items: list[str]
    checked: bool  # whether any picture was compared this week


def week(store: Store, person: Person, zone: str, now: int) -> Week:
    """What was flagged in the last 7 days, how quickly it was cleared, and who helped."""
    since_ms = (now - 7 * DAY_SECONDS) * 1000
    findings = [
        f
        for f in store.list_findings(person.account_id)
        # Not the ones that ended because the route was changed, or because nothing was there after all.
        if person.sees(f.camera) and f.flagged_ms > since_ms and f.ended in (None, "cleared")
    ]
    findings.reverse()
    members = {m.member_id: m for m in store.list_members(person.account_id)}
    tasks = {x.finding_id: x for x in store.list_tasks(person.account_id)}

    def helper(finding) -> str:
        view = task_view(finding, tasks.get(finding.id), members)
        if view.by is None:
            return ""
        moved = view.state == "resolved"
        if view.by == (person.member.member_id if person.member else RESIDENT):
            return " " + (t("You said it was moved.") if moved else t("You offered to take care of it."))
        if view.by == RESIDENT:
            name = person.member.home_name
        else:
            name = members[view.by].name if view.by in members else t("Someone")
        return " " + (t("{name} said it was moved.", name=name) if moved else t("{name} offered to take care of it.", name=name))

    items, took, places = [], [], Places(store, person.account_id)
    for f in findings:
        moment = local(f.flagged_ms // 1000, zone)
        where = places.where(f.camera, f.route_id)
        start = f"{t(WEEKDAYS[moment.weekday()])}, {clock(f.flagged_ms // 1000, zone)}{f' ({where})' if where else ''}: "
        what = f"{t(f.name)}, " if f.name in THINGS else ""
        if f.ended_ms:
            took.append(f.ended_ms - f.flagged_ms)
            items.append(f"{start}{what}{t('clear again after {time}.', time=roughly(took[-1]))}{helper(f)}")
        else:
            items.append(f"{start}{what}{t('not cleared yet.')}{helper(f)}")
    routes = [w for r in store.list_routes(person.account_id) if person.sees(r.camera) and (w := store.get_watch(person.account_id, r.camera, r.route_id))]
    checked = bool(findings) or any(w.checked_ms > since_ms for w in routes)
    if not checked:
        return Week(t("ClearPath had no usable pictures of the route this week, so it can't say how things were."), [], False)
    if not findings:
        return Week(t("Nothing was flagged this week."), [], True)
    if len(findings) == 1:
        count = t("1 possible obstruction this week.")
    else:
        count = t("{count} possible obstructions this week.", count=len(findings))
    if not took:
        cleared = t("None are clear yet.") if len(findings) > 1 else t("It isn't clear yet.")
    elif len(findings) == 1:
        cleared = t("It was clear again after {time}.", time=roughly(took[0]))
    else:
        usual = roughly(int(median(took)))
        if len(took) == len(findings):
            cleared = t("All were cleared, usually after {time}.", time=usual)
        elif len(took) == 1:
            cleared = t("1 was cleared, usually after {time}.", time=usual)
        else:
            cleared = t("{count} were cleared, usually after {time}.", count=len(took), time=usual)
    return Week(f"{count} {cleared}", items, True)


# ── Links to stop the weekly email, without a sign-in ──────────────────────


def email_key(store: Store, person: Person) -> tuple[str, str] | None:
    """Their confirmed address and the secret for links in emails to them."""
    if person.member:
        m = person.member
        return (m.email, m.alert_key) if m.email and m.alert_confirmed == m.email and m.alert_key else None
    settings = store.get_alerts(person.account_id)
    return (settings.email, settings.link_token) if settings and settings.email else None


def weekly_email(person: Person, summary: Week, address: str, key: str, base_url: str, store: Store) -> Email:
    stop = f"{base_url}/weekly/stop?a={pack(person.account_id, person.id, key)}"
    if person.member:
        subject, link = t("The week at {home}'s home", home=person.member.home_name), f"{base_url}/shared"
    else:
        subject, link = t("Your week on ClearPath"), email_link(base_url, "/alerts/open", store.get_alerts(person.account_id))
    return compose(
        address,
        subject,
        [summary.headline, *summary.items],
        button=(t("Open ClearPath"), link),
        after_button=[t("ClearPath only checks when the camera sees movement, and it can miss things.")],
        footer=[t("You get this once a week."), (t("Stop the weekly summary"), stop)],
        unsubscribe_url=stop,
        site=base_url,
    )


# ── Sending ────────────────────────────────────────────────────────────────


class Reminders:
    def __init__(
        self,
        store: Store,
        emails: EmailSender | None,
        push: PushSender | None,
        base_url: str,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.store, self.emails, self.push, self.base_url, self.now = store, emails, push, base_url, now
        self.email_alerts = ObstructionAlerts(store, emails, base_url, now) if emails else None

    def after_check(self, watch: RouteWatch) -> None:
        """A new picture was compared. Tell whoever should hear about it. Raises if that failed for
        someone, after trying the others."""
        if not self._is_current(watch):
            return  # a newer picture or a change came in between
        now = int(self.now())
        failures = [self._attempt(self.email_alerts.after_check, watch)] if self.email_alerts else []
        turns = Turns(self.store, watch.account_id, now)
        for person in people(self.store, watch.account_id):
            failures.append(self._safely(self._alert, person, [watch], turns, now))
            failures.append(self._safely(self._moved, person, [watch], now))
        if failed := [f for f in failures if f]:
            raise failed[0]

    def _is_current(self, watch: RouteWatch) -> bool:
        latest = self.store.get_watch(watch.account_id, watch.camera, watch.route_id)
        return latest is not None and latest.version == watch.version

    def run(self, seconds_left: Callable[[], float] = lambda: float("inf")) -> int:
        """Everything that is due now, for every home. How many homes were looked at. With a queue,
        handlers.py has the worker do each home by itself instead."""
        done = 0
        accounts = self.store.list_linked()
        for account in accounts:
            if seconds_left() < 20:
                log.error("reminders stopped early", extra={"done": done, "accounts": len(accounts)})
                break
            try:
                self.for_home(account.account_id)
            except Exception:
                metrics.count("RemindersFailed")
                log.exception("reminders failed", extra={"account_id": account.account_id})
            done += 1
        return done

    def for_home(self, account_id: str) -> None:
        if self.store.get_linked(account_id) is None:
            return
        now = int(self.now())
        everyone = [(p, s) for p in people(self.store, account_id) if (s := self.store.get_notify(account_id, p.id))]
        for person, settings in everyone:
            if settings.undelivered:
                self._safely(self._deliver_rest, person, now)
        alerts = self.store.get_alerts(account_id)
        emails = (alerts and alerts.enabled) or any(wants_email(m) for m in self.store.list_members(account_id))
        emails = bool(emails and self.email_alerts)
        if not emails and not any(s.alerts or s.bedtime or s.weekly or s.moved for _, s in everyone):
            return
        turns = Turns(self.store, account_id, now)
        watches: list[tuple[WalkingRoute, RouteWatch | None]] = []
        for route in self.store.list_routes(account_id):
            watch = self.store.get_watch(account_id, route.camera, route.route_id)
            # What was found on an earlier version of the route no longer applies.
            watches.append((route, watch if watch and watch.route_version == route.version else None))
        recent = [w for _, w in watches if w and w.last_ms / 1000 > now - DAY_SECONDS]
        if emails:
            # What failed, or had to wait for someone's turn or for the day to be over.
            for watch in recent:
                self._attempt(self.email_alerts.after_check, watch)
        for person, _ in everyone:
            self._safely(self._alert, person, recent, turns, now)
            self._safely(self._moved, person, recent, now)
            self._safely(self._bedtime, person, watches, now)
            self._safely(self._weekly, person, now)

    @staticmethod
    def _attempt(step: Callable, watch: RouteWatch) -> Exception | None:
        try:
            step(watch)
        except Exception as exc:
            metrics.count("AlertsNotSent")
            log.exception("email alerts failed", extra={"account_id": watch.account_id})
            return exc
        return None

    def _safely(self, step: Callable, person: Person, *args) -> Exception | None:
        """One person's trouble shouldn't cost the others their message."""
        try:
            step(person, *args)
        except Exception as exc:
            metrics.count("RemindersFailed")
            log.exception("reminder failed", extra={"account_id": person.account_id, "person": person.id})
            return exc
        return None

    def _send(
        self,
        person: Person,
        due: Callable[[NotifySettings], dict | None],
        send: Callable[[], list[dict] | None],
        kind: str,
    ) -> None:
        """`due` gives what to write down after sending, or None if it isn't due any more: something
        else may have been sent since this was prepared. `send` gives the devices that didn't get it,
        or None if nobody did."""
        ids = {"account_id": person.account_id, "person": person.id, "kind": kind}
        with sending(self.store, person.account_id, person.id):
            settings = self.store.get_notify(person.account_id, person.id)
            if settings is None or due(settings) is None:
                return
            missed = send()
            if missed is None:
                metrics.count("AlertsNotSent")
                log.warning("reminder not sent", extra=ids)
                return
            log.info("reminder sent", extra={**ids, "devices_missed": len(missed)})
            for _ in range(10):  # they may be changing their settings at the same moment
                settings = self.store.get_notify(person.account_id, person.id)
                if settings is None:
                    return
                changes = due(settings) or {}
                rest = [*settings.undelivered, *missed][-20:]
                if self.store.put_notify(replace(settings, **changes, undelivered=rest)):
                    return
            log.error("sent, but not remembered: it may be sent again", extra=ids)

    def _deliver_rest(self, person: Person, now: int) -> None:
        """Try the devices again that missed a notification, for as long as it's still useful."""
        with sending(self.store, person.account_id, person.id):
            settings = self.store.get_notify(person.account_id, person.id)
            if settings is None or not settings.undelivered:
                return
            devices = {d.id: d for d in self._devices(person)}
            rest = []
            for one in settings.undelivered:
                device = devices.get(one["device"])
                if device is None or one["until"] <= now:
                    continue
                if send_to(self.store, self.push, [device], Notification(**one["note"])).failed:
                    rest.append(one)
            for _ in range(10):
                if self.store.put_notify(replace(settings, undelivered=rest)):
                    return
                settings = self.store.get_notify(person.account_id, person.id)
                if settings is None:
                    return

    def _push_all(self, devices: list[Device], note: Notification) -> list[dict] | None:
        """The devices to try again later, or None if not one got it."""
        done = send_to(self.store, self.push, devices, note)
        if not done:
            return None
        until = int(self.now()) + UNDELIVERED_SECONDS
        return [{"device": d.id, "until": until, "note": asdict(note)} for d in done.failed]

    def _devices(self, person: Person) -> list[Device]:
        if not self.push:
            return []
        devices = self.store.list_devices(person.account_id, person.id)
        signed_in = [d for d in devices if self._is_signed_in(person, d)]
        for device in devices:
            if device not in signed_in:
                # Someone else may have this device by now, so it hears nothing more about this home.
                settings = self.store.get_notify(person.account_id, person.id)
                with speaking(settings.language if settings else ""):
                    note = Notification(
                        t("Notifications have stopped"), t("Open ClearPath and sign in to turn them on again."), "/", "signed-out"
                    )
                self.push.send(device, note)
                self.store.delete_device(device.account_id, device.person, device.id)
        return signed_in

    def _is_signed_in(self, person: Person, device: Device) -> bool:
        if person.member:
            return self.store.family_session_member(person.account_id, device.session_hash) == person.id
        return self.store.has_session(person.account_id, device.session_hash)

    def _alert(self, person: Person, watches: list[RouteWatch], turns: Turns, now: int) -> None:
        settings = self.store.get_notify(person.account_id, person.id)
        if not settings or not settings.alerts:
            return
        things, alerted, where = [], dict(settings.alerted), []
        places = Places(self.store, person.account_id)
        for watch in watches:
            if not person.sees(watch.camera):
                continue
            new = news(watch, settings.alerted.get(watch.key, 0))
            if person.member:
                new = [x for x in new if turns.reached(person.member, watch, x)]
            if new:
                things += new
                alerted[watch.key] = max(x.flagged_ms for x in new)
                where.append(watch)
        if not things:
            return
        ids = {"account_id": person.account_id, "person": person.id, "things": len(things)}
        if is_night(now, settings.zone) and not settings.nights:
            log.info("notification on hold: it's night there", extra=ids)
            return
        if now - settings.alert_sent_at < ALERT_GAP_SECONDS:
            log.info("notification on hold: another one just went out", extra=ids)
            return
        devices = self._devices(person)
        if not devices:
            log.info("no notification: no device is signed up", extra=ids)
            return
        passed = bool(person.member) and turns.passed_on(person.member, watches)
        with speaking(settings.language):
            named = [place for w in where if (place := places.where(w.camera, w.route_id))]
            note = alert_note(person, things, named, passed)

        def due(latest: NotifySettings) -> dict | None:
            if not latest.alerts or latest.alert_sent_at != settings.alert_sent_at:
                return None
            return {"alert_sent_at": now, "alerted": alerted}

        self._send(person, due, lambda: self._push_all(devices, note), "alert")

    def _moved(self, person: Person, watches: list[RouteWatch], now: int) -> None:
        if person.member:
            return
        moved = [w for w in watches if camera_moved(w)]
        settings = self.store.get_notify(person.account_id, person.id) if moved else None
        if not settings or not settings.moved or is_night(now, settings.zone):
            return
        new = [w for w in moved if settings.moved_told.get(w.key) != moved_time(w)]
        if not new or now - settings.moved_sent_at < DAY_SECONDS:
            return
        devices = self._devices(person)
        if not devices:
            return
        with speaking(settings.language):
            note = moved_note(person, new[0], Places(self.store, person.account_id).where(new[0].camera, new[0].route_id))
        told = {**settings.moved_told, new[0].key: moved_time(new[0])}

        def due(latest: NotifySettings) -> dict | None:
            if not latest.moved or latest.moved_sent_at != settings.moved_sent_at:
                return None
            return {"moved_sent_at": now, "moved_told": told}

        self._send(person, due, lambda: self._push_all(devices, note), "camera moved")

    def _bedtime(self, person: Person, watches: list[tuple[WalkingRoute, RouteWatch | None]], now: int) -> None:
        settings = self.store.get_notify(person.account_id, person.id)
        if not settings or not settings.bedtime:
            return
        here = local(now, settings.zone)
        today = here.date().isoformat()
        late = here.hour * 60 + here.minute - settings.bedtime_at
        if settings.bedtime_day == today or not 0 <= late < BEDTIME_WINDOW:
            return
        theirs = [(route, w) for route, w in watches if person.sees(route.camera)]
        devices = self._devices(person) if theirs else []
        if not devices:
            return
        with speaking(settings.language):
            note = bedtime_note(person, theirs, Places(self.store, person.account_id), settings.zone, now)

        def due(latest: NotifySettings) -> dict | None:
            return {"bedtime_day": today} if latest.bedtime and latest.bedtime_day != today else None

        self._send(person, due, lambda: self._push_all(devices, note), "bedtime")

    def _weekly(self, person: Person, now: int) -> None:
        settings = self.store.get_notify(person.account_id, person.id)
        if not settings or not settings.weekly or is_night(now, settings.zone):
            return
        here = local(now, settings.zone)
        # Due from Sunday evening. Monday is for when Sunday's email had already been used.
        if here.weekday() == SUNDAY and here.hour >= WEEKLY_HOUR:
            sunday = here.date()
        elif here.weekday() == 0:
            sunday = here.date() - timedelta(days=1)
        else:
            return
        if settings.weekly_day == sunday.isoformat():
            return
        contact = email_key(self.store, person) if self.emails else None

        def due(latest: NotifySettings) -> dict | None:
            if not latest.weekly or latest.weekly_day == sunday.isoformat():
                return None
            if contact and self._emailed_on(person, here.date(), settings.zone):
                return None  # today's one email went out a moment ago
            return {"weekly_day": sunday.isoformat(), **({"weekly_email_at": now} if contact else {})}

        with speaking(settings.language):
            summary = week(self.store, person, settings.zone, now)
        if contact:
            if self._emailed_on(person, here.date(), settings.zone):
                return
            with speaking(settings.language):
                email = weekly_email(person, summary, *contact, self.base_url, self.store)
            self._send(person, due, lambda: [] if self.emails.send(email) else None, "weekly email")
        elif devices := self._devices(person):
            page = f"/shared/week{person.query}" if person.member else "/week"
            with speaking(settings.language):
                home = person.member.home_name if person.member else ""
                title = t("The week at {home}'s home", home=home) if home else t("Your week on ClearPath")
            note = Notification(title, summary.headline, page, f"weekly-{person.id}")
            self._send(person, due, lambda: self._push_all(devices, note), "weekly notification")

    def _emailed_on(self, person: Person, day: date, zone: str) -> bool:
        if person.member:
            member = self.store.get_member(person.account_id, person.id)
            sent_at = member.alert_sent_at if member else 0
        else:
            alerts = self.store.get_alerts(person.account_id)
            sent_at = alerts.last_sent_at if alerts else 0
        return local(sent_at, zone).date() == day


@dataclass(frozen=True)
class Delivery:
    """True if at least one device's push service accepted it."""

    sent: list[Device]
    failed: list[Device]  # for a reason that may pass

    def __bool__(self) -> bool:
        return bool(self.sent)


def send_to(store: Store, push: PushSender, devices: list[Device], note: Notification) -> Delivery:
    """Forgets devices that are gone."""
    done: dict[Result, list[Device]] = {result: [] for result in Result}
    for device in devices:
        result = push.send(device, note)
        done[result].append(device)
        if result is Result.GONE:
            store.delete_device(device.account_id, device.person, device.id)
    return Delivery(done[Result.SENT], done[Result.FAILED])
