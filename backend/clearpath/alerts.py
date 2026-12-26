"""Emailing the resident when something becomes a possible obstruction.

This runs after every checked picture and looks at what is on the route now, not only at
what just changed. So something found while alerts are on hold is still reported once the
wait is over, if it's still there, and a failed email is tried again with the next picture.
Each thing is reported once.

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
from collections.abc import Callable
from dataclasses import replace
from urllib.parse import urlencode

from .emails import Email, EmailSender, compose
from .sessions import join_token
from .store import AlertSettings, RouteWatch, Store, WatchedThing

log = logging.getLogger(__name__)

DAY_SECONDS = 24 * 60 * 60
# What the resident can choose, besides off.
FREQUENCIES = {1: "At most one email a day", 7: "At most one email a week"}


def email_link(base_url: str, path: str, settings: AlertSettings) -> str:
    return f"{base_url}{path}?{urlencode({'a': join_token(settings.account_id, settings.link_token)})}"


def _roughly(ms: int) -> str:
    minutes = ms / 60_000
    if minutes < 90:
        return f"about {max(5, round(minutes / 5) * 5)} minutes"
    if minutes < 36 * 60:
        return f"about {round(minutes / 60)} hours"
    return f"about {round(minutes / (24 * 60))} days"


def obstruction_email(settings: AlertSettings, things: list[WatchedThing], base_url: str) -> Email:
    # Durations rather than times of day, because we don't know the resident's time zone.
    longest = _roughly(max(t.seen_ms - t.first_ms for t in things))
    if len(things) == 1:
        found = f"Something new has been in the same spot on your walking route for {longest}."
    else:
        found = f"{len(things)} new things are on your walking route. The first has been there for {longest}."
    stop = email_link(base_url, "/alerts/unsubscribe", settings)
    return compose(
        settings.email or "",
        "Possible obstruction on your walking route",
        [found, "ClearPath can't tell what it is. Have a look at the picture, with the spot marked, to see if it needs moving."],
        button=("See the picture", email_link(base_url, "/alerts/open", settings)),
        after_button=[
            "If nothing is in the way, you can tell ClearPath on the same page.",
            "The picture isn't in this email because it shows the inside of your home.",
        ],
        footer=[f"{FREQUENCIES[settings.every_days]}.", ("Get fewer of these emails, or none", stop)],
        unsubscribe_url=stop,
    )


class ObstructionAlerts:
    def __init__(
        self, store: Store, emails: EmailSender, base_url: str, now: Callable[[], float] = time.time
    ) -> None:
        self.store = store
        self.emails = emails
        self.base_url = base_url
        self.now = now

    def after_check(self, watch: RouteWatch) -> bool:
        """Send an alert if there is something new to say and it isn't too soon. Whether one was sent."""
        ids = {"account_id": watch.account_id, "camera": watch.camera}
        now = int(self.now())
        for _ in range(5):
            before = self.store.get_alerts(watch.account_id)
            if before is None or not before.enabled or not before.email:
                return False
            told = before.alerted.get(watch.camera, 0)
            # Only things the newest picture shows, so the email is true when it's sent.
            things = [t for t in watch.things if t.flagged_ms > told and t.seen_ms == watch.last_ms]
            if not things:
                return False
            if now - before.last_sent_at < before.every_days * DAY_SECONDS:
                log.info("alert on hold: too soon after the last one", extra=ids)
                return False
            newest = max(t.flagged_ms for t in things)
            claim = replace(before, last_sent_at=now, alerted={**before.alerted, watch.camera: newest})
            # Saved before sending, so two pictures handled at the same time can't both send.
            if self.store.put_alerts(claim):
                break
        else:
            log.warning("alert not sent: the settings kept changing", extra=ids)
            return False

        if self.emails.send(obstruction_email(claim, things, self.base_url)):
            log.info("alert sent", extra={**ids, "things": len(things)})
            return True
        self._undo(before, claim, watch.camera)
        return False

    def _undo(self, before: AlertSettings, claim: AlertSettings, camera: str) -> None:
        """The email wasn't accepted. Put the claim back so the next picture tries again."""
        for _ in range(5):
            current = self.store.get_alerts(before.account_id)
            if current is None or current.last_sent_at != claim.last_sent_at:
                return
            alerted = {**current.alerted, camera: before.alerted.get(camera, 0)}
            if self.store.put_alerts(replace(current, last_sent_at=before.last_sent_at, alerted=alerted)):
                return
