"""Emailing the resident, and family who asked for it, when something becomes a possible obstruction.

This runs after every checked picture and looks at what is on the route now, not only at
what just changed. So something found while alerts are on hold is still reported once the
wait is over, if it's still there. A failed email is tried again by the next picture or the timer
in reminders.py, whichever comes first.

Messages to one person go one at a time (`sending`): look at what they were told, send, and then
write down that it was sent. Being cut off just after sending means one email twice, which is better
than writing it down first and never sending the only warning.

Ring's design guide allows one routine email a day at most, so that is the most we offer.

The email has no picture. It would stay in the inbox long after the 7 days we keep pictures
for, and after the resident deletes their data. It links to the page that shows it instead.

Links in emails carry AlertSettings.link_token. Emails get forwarded, so on its own it only
allows changing how often alerts come, and asking for a sign-in code, which goes to the
resident's confirmed address. It never shows a picture.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from urllib.parse import urlencode

from . import metrics
from .emails import Email, EmailSender, compose
from .family import pack
from .i18n import language_of, later, speaking, t
from .locks import held, sending_to
from .places import Places
from .sessions import join_token
from .store import RESIDENT_ID, AlertSettings, Member, RouteWatch, Store, WatchedThing
from .things import THINGS, looks_like
from .turns import Turns, local, wants_email

log = logging.getLogger(__name__)

DAY_SECONDS = 24 * 60 * 60
# What the resident can choose, besides off.
FREQUENCIES = {1: later("At most one email a day"), 7: later("At most one email a week")}


# Longer than an email or a notification to all of someone's devices can take.
SEND_LEASE_SECONDS = 120
SEND_WAIT_SECONDS = 10


@contextmanager
def sending(store: Store, account_id: str, person: str) -> Iterator[None]:
    """Only one message to a person at a time, so that two can't both be today's."""
    with held(store, account_id, sending_to(person), seconds=SEND_LEASE_SECONDS, wait=SEND_WAIT_SECONDS):
        yield


def email_link(base_url: str, path: str, settings: AlertSettings) -> str:
    return f"{base_url}{path}?{urlencode({'a': join_token(settings.account_id, settings.link_token)})}"


def news(watch: RouteWatch, told_ms: int) -> list[WatchedThing]:
    """Possible obstructions the newest picture shows, flagged since `told_ms`. Not what the AI doubts."""
    return [t for t in watch.things if t.news_ms > told_ms and t.seen_ms == watch.last_ms and not t.doubted]


def weekly_email_today(store: Store, account_id: str, person: str, now: int) -> bool:
    """Whether the weekly summary (reminders.py) was already today's one email."""
    settings = store.get_notify(account_id, person)
    if not settings or not settings.weekly_email_at:
        return False
    return local(settings.weekly_email_at, settings.zone).date() == local(now, settings.zone).date()


def roughly(ms: int) -> str:
    minutes = ms / 60_000
    if minutes < 90:
        return t("about {count} minutes", count=max(5, round(minutes / 5) * 5))
    if minutes < 36 * 60:
        return t("about {count} hours", count=round(minutes / 60))
    return t("about {count} days", count=round(minutes / (24 * 60)))


def _only_name(things: list[WatchedThing]) -> str:
    """What it is, if there is one thing and ClearPath can name it."""
    return t(things[0].name) if len(things) == 1 and things[0].name in THINGS else ""


def _unsure(things: list[WatchedThing]) -> str:
    return t("ClearPath can be wrong about that.") if _only_name(things) else t("ClearPath can't tell what it is.")


def obstruction_email(settings: AlertSettings, things: list[WatchedThing], base_url: str, where: str = "") -> Email:
    # Durations rather than times of day, because we don't know the resident's time zone.
    longest = roughly(max(t.seen_ms - t.first_ms for t in things))
    if len(things) == 1:
        found = t("Something new has been in the same spot on your walking route for {time}.", time=longest)
        found += f" {looks_like(things[0].name)}" if things[0].name else ""
    else:
        found = t(
            "{count} new things are on your walking route. The first has been there for {time}.", count=len(things), time=longest
        )
    if where:
        found += " " + t("Where: {place}.", place=where)
    stop = email_link(base_url, "/alerts/unsubscribe", settings)
    return compose(
        settings.email or "",
        t("Possible obstruction on your walking route: {name}", name=name)
        if (name := _only_name(things))
        else t("Possible obstruction on your walking route"),
        [found, f"{_unsure(things)} {t('Have a look at the picture, with the spot marked, to see if it needs moving.')}"],
        button=(t("See the picture"), email_link(base_url, "/alerts/open", settings)),
        after_button=[
            t('If nothing is in the way, press "This was wrong" in ClearPath, so it can learn.'),
            t("The picture isn't in this email because it shows the inside of your home."),
        ],
        footer=[f"{t(FREQUENCIES[settings.every_days])}.", (t("Get fewer of these emails, or none"), stop)],
        unsubscribe_url=stop,
        site=base_url,
    )


# ── Family ─────────────────────────────────────────────────────────────────


def family_link(base_url: str, path: str, member: Member) -> str:
    """For links in emails to family. It only confirms or stops their emails; it never signs anyone in."""
    return f"{base_url}{path}?{urlencode({'a': pack(member.account_id, member.member_id, member.alert_key or '')})}"


def family_email(
    member: Member, things: list[WatchedThing], base_url: str, where: str = "", turn_passed: bool = False
) -> Email:
    home = member.home_name
    longest = roughly(max(t.seen_ms - t.first_ms for t in things))
    if len(things) == 1:
        found = t("Something new has been in the same spot on {home}'s walking route for {time}.", home=home, time=longest)
        found += f" {looks_like(things[0].name)}" if things[0].name else ""
    else:
        found = t(
            "{count} new things are on {home}'s walking route. The first has been there for {time}.",
            count=len(things),
            home=home,
            time=longest,
        )
    if where:
        found += " " + t("Where: {place}.", place=where)
    if turn_passed:
        found += " " + t("Nobody has said they'll take care of it yet.")
    stop = family_link(base_url, "/shared/alerts/stop", member)
    return compose(
        member.email or "",
        t("Possible obstruction at {home}'s home: {name}", home=home, name=name)
        if (name := _only_name(things))
        else t("Possible obstruction at {home}'s home", home=home),
        [found, f"{_unsure(things)} {t("Open ClearPath to say you'll take care of it, so others know.")}"],
        button=(t("Open ClearPath"), f"{base_url}/shared"),
        after_button=[t("Open this on a device where you're signed in to ClearPath.")],
        footer=[f"{t(FREQUENCIES[member.alert_days])}.", (t("Stop these emails"), stop)],
        unsubscribe_url=stop,
        site=base_url,
    )


def _tell_member(store: Store, emails: EmailSender, base_url: str, member_id: str, watch: RouteWatch, now: int) -> bool:
    ids = {"account_id": watch.account_id, "member": member_id}
    # Read again now that nothing else is being sent to them.
    member = store.get_member(watch.account_id, member_id)
    if member is None or not wants_email(member) or watch.camera not in member.cameras:
        return False
    if now - member.alert_sent_at < member.alert_days * DAY_SECONDS:
        return False
    if weekly_email_today(store, watch.account_id, member_id, now):
        return False
    turns = Turns(store, watch.account_id, now)
    things = [t for t in news(watch, member.alerted.get(watch.key, 0)) if turns.reached(member, watch, t)]
    if not things:
        return False
    with speaking(language_of(store, watch.account_id, member_id)):
        where = Places(store, watch.account_id).where(watch.camera, watch.route_id)
        email = family_email(member, things, base_url, where, turns.passed_on(member, [watch]))
    if not emails.send(email):
        metrics.count("AlertsNotSent")
        return False
    alerted = {**member.alerted, watch.key: max(t.news_ms for t in things)}
    store.update_member(watch.account_id, member_id, alert_sent_at=now, alerted=alerted)
    log.info("family alert sent", extra=ids)
    return True


def tell_family(store: Store, emails: EmailSender, base_url: str, watch: RouteWatch, now: int) -> int:
    """Email each invited person who asked for it and may see this camera. How many were sent.
    Everyone has their own limit and their own record of what they were told. Someone whose turn
    hasn't come (turns.py) hears later, from the timer in reminders.py."""
    sent = 0
    for member in store.list_members(watch.account_id):
        if not wants_email(member) or watch.camera not in member.cameras or not news(watch, member.alerted.get(watch.key, 0)):
            continue
        try:
            with sending(store, watch.account_id, member.member_id):
                sent += _tell_member(store, emails, base_url, member.member_id, watch, now)
        except Exception:
            # One person's trouble shouldn't cost the others their email.
            metrics.count("AlertsNotSent")
            log.exception("family alert failed", extra={"account_id": watch.account_id, "member": member.member_id})
    return sent


class ObstructionAlerts:
    def __init__(
        self, store: Store, emails: EmailSender, base_url: str, now: Callable[[], float] = time.time
    ) -> None:
        self.store = store
        self.emails = emails
        self.base_url = base_url
        self.now = now

    def after_check(self, watch: RouteWatch) -> bool:
        """Tell whoever should hear about it. Whether an email went to the resident."""
        try:
            return self._tell_resident(watch)
        finally:
            # Family alerts are their own choice, so they don't depend on the resident's.
            tell_family(self.store, self.emails, self.base_url, watch, int(self.now()))

    def _tell_resident(self, watch: RouteWatch) -> bool:
        """Send an alert if there is something new to say and it isn't too soon. Whether one was sent."""
        ids = {"account_id": watch.account_id, "camera": watch.camera}
        now = int(self.now())
        settings = self.store.get_alerts(watch.account_id)
        if settings is None or not news(watch, settings.alerted.get(watch.key, 0)):
            return False
        with sending(self.store, watch.account_id, RESIDENT_ID):
            # Read again now that nothing else is being sent to them.
            settings = self.store.get_alerts(watch.account_id)
            if settings is None or not settings.enabled or not settings.email:
                return False
            # Only things the newest picture shows, so the email is true when it's sent.
            things = news(watch, settings.alerted.get(watch.key, 0))
            if not things:
                return False
            if now - settings.last_sent_at < settings.every_days * DAY_SECONDS:
                log.info("alert on hold: too soon after the last one", extra=ids)
                return False
            if weekly_email_today(self.store, watch.account_id, RESIDENT_ID, now):
                log.info("alert on hold: the weekly summary was today's email", extra=ids)
                return False
            with speaking(language_of(self.store, watch.account_id, RESIDENT_ID)):
                where = Places(self.store, watch.account_id).where(watch.camera, watch.route_id)
                email = obstruction_email(settings, things, self.base_url, where)
            if not self.emails.send(email):
                metrics.count("AlertsNotSent")
                return False
            self._remember(watch, max(t.news_ms for t in things), now)
        log.info("alert sent", extra={**ids, "things": len(things)})
        return True

    def _remember(self, watch: RouteWatch, newest: int, now: int) -> None:
        for _ in range(10):  # the resident may be changing their settings at the same moment
            settings = self.store.get_alerts(watch.account_id)
            if settings is None:
                return
            alerted = {**settings.alerted, watch.key: newest}
            if self.store.put_alerts(replace(settings, last_sent_at=now, alerted=alerted)):
                return
        log.error("sent, but not remembered: it may be sent again", extra={"account_id": watch.account_id})
