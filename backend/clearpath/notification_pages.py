"""Choosing notifications, and the weekly summary (what is sent, and when, is in reminders.py).

For the resident, and the same again under /shared for each person they invited (with ?home= if
they help in several homes, as in family_pages.py):
  GET    /notifications                 the page
  GET    /week                          the last 7 days, as in the weekly summary
  GET    /api/notifications             what this person chose
  PUT    /api/notifications             change it
  PUT    /api/notifications/device      send notifications to this browser
  DELETE /api/notifications/device      stop
  POST   /api/notifications/test        try it on this browser

Only the resident:
  PUT    /api/notifications/turns       tell family one after another, and in which order

From the weekly email, without a sign-in:
  GET, POST /weekly/stop

  GET    /sw.js                         the script the browser runs when a notification arrives
  GET    /offline                       what it shows without a connection
"""

import html
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import family
from .crypto import mask_email
from .deletion import forget_if_gone
from .emails import EmailSender
from .i18n import t
from .pages import NAV, PRIVATE, STATIC_DIR, load, render, signed_out
from .push import Notification, PushSender, usable_address, usable_keys
from .reminders import Person, email_key, send_to, week
from .sessions import current_session, renew
from .store import RESIDENT_ID, Device, NotifySettings, Store
from .turns import TURN_HOURS, hears, in_order, is_zone
from .walking_routes import require_json

log = logging.getLogger(__name__)

MAX_DEVICES = 10
TESTS_PER_DAY, TEST_GAP_SECONDS = 20, 5
BEDTIMES = range(19 * 60, 22 * 60 + 31, 30)  # 7 PM to 10:30 PM, so the check never crosses midnight


class DeviceInput(BaseModel):
    endpoint: str = Field(max_length=2000)
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)
    zone: str = Field(default="", max_length=64)


class EndpointInput(BaseModel):
    endpoint: str = Field(max_length=2000)


class ChoicesInput(BaseModel):
    alerts: bool
    bedtime: bool
    bedtime_at: int
    weekly: bool
    nights: bool | None = None  # left out by a page from before this existed
    moved: bool | None = None  # left out for family, who don't get it
    zone: str = Field(default="", max_length=64)


class TurnsInput(BaseModel):
    hours: Literal[0, 2, 4, 8]  # 0 tells everyone at once
    order: list[str] = Field(max_length=family.MAX_MEMBERS)
    zone: str = Field(default="", max_length=64)


assert set(TURN_HOURS) == {2, 4, 8}  # noqa: S101


@dataclass(frozen=True)
class Visitor:
    """Whoever is signed in, and the sign-in itself."""

    person: Person
    session_hash: str


def create_router(store: Store, push: PushSender | None, emails: EmailSender | None) -> APIRouter:
    router = APIRouter()
    json_only = [Depends(require_json)]

    # ── Saving ──────────────────────────────────────────────────────────────

    def settings_of(person: Person) -> NotifySettings:
        return store.get_notify(person.account_id, person.id) or NotifySettings(person.account_id, person.id)

    def still_allowed(person: Person) -> None:
        """They may have been removed, or the account deleted, while something was saving. Keep nothing."""
        if forget_if_gone(store, None, person.account_id):
            pass
        elif person.member is None or store.get_member(person.account_id, person.id):
            return
        else:
            store.remove_member(person.account_id, person.id)
        raise HTTPException(401, t("Please sign in again."))

    def change(person: Person, update: Callable[[NotifySettings], NotifySettings], zone: str = "") -> NotifySettings:
        for _ in range(5):
            new = update(settings_of(person))
            if is_zone(zone):
                new = replace(new, zone=zone)
            if store.put_notify(new):
                still_allowed(person)
                return new
        raise HTTPException(409, t("Something else was being saved at the same time. Please try again."))

    def state(person: Person) -> dict:
        settings = settings_of(person)
        contact = email_key(store, person) if emails else None
        turns = None
        if person.member is None:
            members = in_order([m for m in store.list_members(person.account_id) if m.joined_at], settings.turn_order)
            turns = {
                "hours": settings.turn_hours,
                "people": [{"id": m.member_id, "name": m.name, "hears": hears(store, m)} for m in members],
            }
        return {
            "key": push.public_key if push else None,
            "devices": [d.id for d in store.list_devices(person.account_id, person.id)],
            "alerts": settings.alerts,
            "nights": settings.nights,
            "bedtime": settings.bedtime,
            "bedtime_at": settings.bedtime_at,
            "bedtimes": list(BEDTIMES),
            "weekly": settings.weekly,
            "moved": settings.moved if person.member is None else None,
            "email": mask_email(contact[0]) if contact else None,
            "turns": turns,
        }

    # ── The same pages for the resident and for family ──────────────────────

    def add_pages(prefix: str, find: Callable[[Request, str], Visitor | None], show: Callable[..., Response]) -> None:
        def visitor(request: Request, response: Response, home: str = "") -> Visitor:
            found = find(request, home)
            if found is None:
                raise HTTPException(401, t("Please sign in again."))
            response.headers.update(PRIVATE)
            return found

        Signed = Annotated[Visitor, Depends(visitor)]
        api = f"/api{prefix}/notifications"

        @router.get(f"{prefix}/notifications", response_class=HTMLResponse)
        def page(request: Request, home: str = "") -> Response:
            return show(request, home, t("Phone and reminders"), lambda person: load("notifications.html"), ["notifications.js"])

        @router.get(f"{prefix}/week", response_class=HTMLResponse)
        def week_page(request: Request, home: str = "") -> Response:
            return show(request, home, t("This week"), week_html, [])

        @router.get(api)
        def read(who: Signed) -> dict:
            return state(who.person)

        @router.put(api, dependencies=json_only)
        def choose(who: Signed, body: ChoicesInput) -> dict:
            if body.bedtime_at not in BEDTIMES:
                raise HTTPException(422, t("Choose one of the times in the list."))
            chosen = body.model_dump(exclude={"zone"}, exclude_none=True)
            change(who.person, lambda s: replace(s, **chosen), body.zone)
            log.info("notifications changed", extra={"account_id": who.person.account_id, "person": who.person.id})
            return state(who.person)

        @router.put(f"{api}/device", dependencies=json_only)
        def add_device(who: Signed, body: DeviceInput) -> dict:
            if push is None:
                raise HTTPException(503, t("Notifications aren't set up for ClearPath yet."))
            if not usable_address(body.endpoint) or not usable_keys(body.p256dh, body.auth):
                raise HTTPException(422, t("ClearPath can't send notifications to this browser. Try Chrome, Edge, Firefox or Safari."))
            person = who.person
            devices = store.list_devices(person.account_id, person.id)
            device = Device(
                person.account_id, person.id, body.endpoint, body.p256dh, body.auth, who.session_hash, int(time.time())
            )
            store.put_device(device)
            others = [d for d in devices if d.id != device.id]
            for old in others[: max(0, len(others) + 1 - MAX_DEVICES)]:
                store.delete_device(person.account_id, person.id, old.id)
            # Turning on the first device means they want alerts. After that, keep what they chose.
            first = not devices
            change(person, lambda s: replace(s, alerts=s.alerts or first), body.zone)
            return state(person)

        @router.delete(f"{api}/device", dependencies=json_only)
        def remove_device(who: Signed, body: EndpointInput) -> dict:
            for device in store.list_devices(who.person.account_id, who.person.id):
                if device.endpoint == body.endpoint:
                    store.delete_device(device.account_id, device.person, device.id)
            return state(who.person)

        @router.post(f"{api}/test", dependencies=json_only)
        def test(who: Signed, body: EndpointInput) -> dict:
            person = who.person
            mine = [d for d in store.list_devices(person.account_id, person.id) if d.endpoint == body.endpoint]
            if push is None or not mine:
                raise HTTPException(409, t("Turn notifications on for this device first."))

            def count(settings: NotifySettings) -> NotifySettings:
                now = int(time.time())
                recent = [t for t in settings.tests_at if t > now - 24 * 60 * 60]
                if len(recent) >= TESTS_PER_DAY or (recent and now - recent[-1] < TEST_GAP_SECONDS):
                    raise HTTPException(429, t("That's a lot of tests in a short time. Please wait a little and try again."))
                return replace(settings, tests_at=[*recent, now])

            change(person, count)
            note = Notification(
                t("Notifications are working"), t("ClearPath will reach you like this."), f"{prefix}/notifications{person.query}", "test"
            )
            if not send_to(store, push, mine, note):
                raise HTTPException(502, t("The test couldn't be sent. Turn notifications off and on again, then try once more."))
            return {"status": "sent"}

    def week_html(person: Person) -> str:
        settings = settings_of(person)
        summary = week(store, person, settings.zone, int(time.time()))
        rows = "".join(f'<li class="row"><span>{html.escape(item)}</span></li>' for item in summary.items)
        listing = f'<ul class="rows">{rows}</ul>' if rows else ""
        if person.member:
            whose = t("{home}'s home, the last 7 days", home=html.escape(person.member.home_name))
        else:
            whose = t("The last 7 days")
        back = f'<div class="actions"><a class="button secondary" href="{person.page}">{t("Back to ClearPath")}</a></div>'
        return (
            f"<h1>{whose}</h1><p>{html.escape(summary.headline)}</p>{listing}"
            f'<p class="hint">{t("ClearPath only checks when the camera sees movement, and it can miss things.")}</p>{back}'
        )

    def find_resident(request: Request, home: str = "") -> Visitor | None:
        session = current_session(store, request)
        return Visitor(Person(session.account.account_id), session.token_hash) if session else None

    def show_resident(request: Request, home: str, title: str, body: Callable[[Person], str], scripts: list[str]) -> Response:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(title, body(Person(session.account.account_id)), active="settings", nav=NAV, scripts=scripts)
        renew(store, response, session)
        return response

    def find_family(request: Request, home: str) -> Visitor | None:
        session = family.current_family_session(store, request, home)
        return Visitor(Person(session.member.account_id, session.member), session.token_hash) if session else None

    def show_family(request: Request, home: str, title: str, body: Callable[[Person], str], scripts: list[str]) -> Response:
        homes = family.current_homes(store, request)
        session = family.current_family_session(store, request, home)
        if session is None and homes:
            return RedirectResponse("/shared", status_code=303)  # several homes, and it isn't clear which one
        if session is None:
            return render(t("Signed out"), load("family-signed-out.html"), status=401)
        response = render(title, body(Person(session.member.account_id, session.member)), scripts=scripts)
        family.renew(store, response, homes)
        return response

    add_pages("", find_resident, show_resident)
    add_pages("/shared", find_family, show_family)

    # ── Only the resident ───────────────────────────────────────────────────

    @router.put("/api/notifications/turns", dependencies=json_only)
    def set_turns(request: Request, response: Response, body: TurnsInput) -> dict:
        who = find_resident(request)
        if who is None:
            raise HTTPException(401, t("Please sign in again."))
        response.headers.update(PRIVATE)
        known = {m.member_id for m in store.list_members(who.person.account_id)}
        order = [m for m in dict.fromkeys(body.order) if m in known]
        change(who.person, lambda s: replace(s, turn_hours=body.hours, turn_order=order), body.zone)
        return state(who.person)

    # ── From the weekly email ───────────────────────────────────────────────

    def from_email(a: str) -> Person | None:
        parts = family.unpack(a, 2)
        if parts is None or store.get_linked(parts[0]) is None:
            return None
        account_id, person_id, secret = parts
        person = Person(account_id)
        if person_id != RESIDENT_ID:
            member = store.get_member(account_id, person_id)
            if member is None:
                return None
            person = Person(account_id, member)
        contact = email_key(store, person)
        return person if contact and secrets.compare_digest(contact[1].encode(), secret.encode()) else None

    def note_page(title: str, text: str, form: str = "", status: int = 200) -> HTMLResponse:
        return render(title, f'<section class="card"><h1>{title}</h1><p>{text}</p>{form}</section>', status=status)

    def old_link() -> HTMLResponse:
        return note_page(t("This link doesn't work any more"), t("You can change your summary in ClearPath."), status=404)

    @router.get("/weekly/stop", response_class=HTMLResponse)
    def ask_to_stop(a: str = "") -> HTMLResponse:
        # Opening the link changes nothing, because mail filters open links before people do.
        if from_email(a) is None:
            return old_link()
        form = (
            f'<form method="post" action="/weekly/stop?a={html.escape(a)}">'
            f'<div class="actions"><button>{t("Stop the summary")}</button></div></form>'
        )
        return note_page(t("Stop the weekly summary?"), t("Your other alerts stay as they are."), form)

    @router.post("/weekly/stop", response_class=HTMLResponse)
    def stop(a: str = "") -> HTMLResponse:
        person = from_email(a)
        if person is None:
            return old_link()
        change(person, lambda s: replace(s, weekly=False))
        return note_page(
            t("The weekly summary is off"), t("You can turn it on again in ClearPath, under Phone and reminders.")
        )

    @router.get("/sw.js")
    def service_worker() -> FileResponse:
        # Served from the top so that it covers every page. Browsers must see a new version right away.
        return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @router.get("/offline", response_class=HTMLResponse)
    def offline() -> HTMLResponse:
        # Kept in the browser, so nothing about a home may ever be on it.
        body = f'<section class="card"><h1>{t("You\'re offline")}</h1><p>'
        body += t("ClearPath needs a connection to show how your route is. Check your internet connection, then try again.")
        body += f'</p><div class="actions"><a class="button" href="/">{t("Try again")}</a></div></section>'
        return render(t("Offline"), body)

    return router
