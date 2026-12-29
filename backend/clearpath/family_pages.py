"""Pages and API for family access (the rules are in family.py).

For the resident, with the resident's sign-in:
  GET    /family                      who has access
  GET    /api/family                  the same, as data
  POST   /api/family                  invite someone
  PATCH  /api/family/{member}         change which cameras and whether pictures
  POST   /api/family/{member}/link    a new link, for another device or if the first one ran out
  DELETE /api/family/{member}         remove someone
  GET    /api/tasks                   who is taking care of what
  POST   /api/tasks                   take care of a finding, or mark it as moved

For an invited person:
  GET    /join                        the invitation; the token is after the # so no server or log sees it
  POST   /api/join/look, /api/join
  GET    /shared                      what they were given access to
  GET    /api/shared, /api/shared/picture
  POST   /api/shared/tasks, /api/shared/leave, /shared/sign-out
  PUT    /api/shared/alerts           email alerts for this person: how often, and to which address
                                      (someone who helps in several homes adds ?home=, from /api/shared)
  GET, POST /shared/alerts/confirm    from the email that checks the address
  GET, POST /shared/alerts/stop       from every alert, without a sign-in

Family requests name a finding, never an account or a camera, and a home only by the id this
person has in it, which works only while their own sign-in includes that home. They can't ask for any other
picture: not the approved ones, not older ones, not ones without a finding.
"""

import html as html_lib
import logging
import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import family
from .alerts import FREQUENCIES, family_link
from .crypto import mask_email
from .deletion import forget_if_gone
from .emails import EmailSender, clean_address, compose
from .i18n import remember_language, t
from .images import ImageStore
from .limits import JOIN, Limiter
from .pages import NAV, PRIVATE, load, render, signed_out
from .places import Places
from .sample import NO_EMAILS
from .sessions import current_session, renew, session_required
from .store import Finding, Member, Store, TokenRecord, WalkingRoute, is_sample
from .things import looks_like
from .turns import wants_email
from .walking_routes import editing, require_json

log = logging.getLogger(__name__)

RECENT_SECONDS = 7 * 24 * 60 * 60  # how long family sees that a spot is clear again
FRESH_SECONDS = 24 * 60 * 60  # after this without a usable picture, family is told


class InviteInput(BaseModel):
    name: str = Field(max_length=200)
    home_name: str = Field(max_length=200)  # who the invitation says it's from
    email: str = Field(default="", max_length=300)
    cameras: list[str] = Field(max_length=50)
    pictures: bool


class AccessInput(BaseModel):
    cameras: list[str] = Field(max_length=50)
    pictures: bool


class LinkInput(BaseModel):
    send_email: bool = False


class TokenInput(BaseModel):
    token: str = Field(max_length=1000)


class JoinInput(TokenInput):
    # Made up by the page. If the answer gets lost, the same page may ask again with the same one.
    attempt: str = Field(default="", max_length=100)


class AlertInput(BaseModel):
    every_days: Literal[0, 1, 7]  # 0 is off
    email: str = Field(default="", max_length=300)


class TaskInput(BaseModel):
    finding: str = Field(max_length=200)
    action: Literal["handle", "release", "resolve"]


def create_router(
    store: Store, images: ImageStore | None, emails: EmailSender | None, base_url: str | None, limiter: Limiter
) -> APIRouter:
    router = APIRouter()
    require_session = session_required(store)

    def require_resident(request: Request, response: Response) -> TokenRecord:
        response.headers.update(PRIVATE)
        return require_session(request).account

    def require_family(request: Request, response: Response, home: str = "") -> Member:
        session = family.current_family_session(store, request, home)
        if session is None:
            raise HTTPException(401, t("You no longer have access."))
        response.headers.update(PRIVATE)
        return session.member

    Resident = Annotated[TokenRecord, Depends(require_resident)]
    Family = Annotated[Member, Depends(require_family)]
    json_only = [Depends(require_json)]

    # ── The resident's page ─────────────────────────────────────────────────

    def describe(member: Member) -> dict:
        return {
            "id": member.member_id,
            "name": member.name,
            "email": member.email,
            "cameras": member.cameras,
            "pictures": member.pictures,
            "joined_at": member.joined_at or None,
            "seen_at": member.seen_at or None,
            "invite_expires": member.invite_expires if member.invite_expires > time.time() else None,
        }

    def find_member(account_id: str, member_id: str) -> Member:
        member = store.get_member(account_id, member_id)
        if member is None:
            raise HTTPException(404, t("This person no longer has access."))
        return member

    def check_cameras(account_id: str, cameras: list[str]) -> list[str]:
        known = list(dict.fromkeys(r.camera for r in store.list_routes(account_id)))
        if not known:
            raise HTTPException(409, t("Mark a walking route first. Then you can invite people to help."))
        if not cameras or not set(cameras) <= set(known):
            raise HTTPException(422, t("Choose at least one camera to share."))
        return [c for c in known if c in cameras]

    def still_linked(account_id: str) -> None:
        # The resident removed ClearPath while this was saving. Keep nothing.
        if forget_if_gone(store, None, account_id):
            raise HTTPException(401, t("Please sign in again."))

    def may_email(account_id: str) -> bool:
        """Invitations and address checks go to addresses nobody has confirmed, so there's a daily limit."""
        if is_sample(account_id):
            return False
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if store.count_invite_email(account_id, day) <= family.MAX_INVITE_EMAILS_A_DAY:
            return True
        log.warning("not emailed: daily limit", extra={"account_id": account_id})
        return False

    def email_invite(member: Member, token: str) -> bool:
        if not (emails and base_url and member.email and may_email(member.account_id)):
            return False
        return emails.send(
            compose(
                member.email,
                t("{home} invited you to ClearPath", home=member.home_name),
                [
                    t("Hello {name},", name=member.name),
                    t(
                        "{home} would like your help keeping the walking routes at home clear. "
                        "ClearPath shows you when something may have been left in the way, "
                        "so you can move it or let others know you're on it.",
                        home=member.home_name,
                    ),
                ],
                button=(t("See the invitation"), f"{base_url}/join#{token}"),
                after_button=[t("This link is just for you. It works once, within 7 days.")],
                footer=[t("If you don't know {home}, you can ignore this email.", home=member.home_name)],
                site=base_url,
            )
        )

    @router.get("/family", response_class=HTMLResponse)
    def family_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(t("Family"), load("family.html"), active="settings", nav=NAV, scripts=["family.js"])
        renew(store, response, session)
        return response

    @router.get("/api/family")
    def list_family(account: Resident) -> dict:
        places = Places(store, account.account_id)
        members = store.list_members(account.account_id)
        return {
            "members": [describe(m) for m in members],
            "cameras": [{"id": c, "name": places.camera(c)} for c in dict.fromkeys(r.camera for r in places.routes)],
            "home_name": members[-1].home_name if members else "",
            "email_ready": bool(emails and base_url),
            "full": len(members) >= family.MAX_MEMBERS,
        }

    @router.post("/api/family", dependencies=json_only)
    def invite(account: Resident, body: InviteInput) -> dict:
        account_id = account.account_id
        name, home_name = family.clean_name(body.name), family.clean_name(body.home_name)
        if name is None:
            raise HTTPException(422, t("Check their name. Use letters and spaces, up to 40 characters."))
        if home_name is None:
            raise HTTPException(422, t("Check your name. Use letters and spaces, up to 40 characters."))
        email = clean_address(body.email) if body.email.strip() else None
        if body.email.strip() and email is None:
            raise HTTPException(422, t("That email address doesn't look right."))
        with editing(store, account_id):
            cameras = check_cameras(account_id, body.cameras)
            current = store.list_members(account_id)
            if len(current) >= family.MAX_MEMBERS:
                raise HTTPException(409, t("You can invite up to {count} people. Remove someone first.", count=family.MAX_MEMBERS))
            if email and any(m.email == email for m in current):
                raise HTTPException(409, t("Someone with this email address is already on your list."))
            member, token = family.new_member(account_id, name, home_name, cameras, body.pictures, email)
            store.add_member(member)
        still_linked(account_id)
        log.info("family member invited", extra={"account_id": account_id, "member": member.member_id})
        return {"member": describe(member), "token": token, "emailed": email_invite(member, token)}

    @router.patch("/api/family/{member_id}", dependencies=json_only)
    def change_access(account: Resident, member_id: str, body: AccessInput) -> dict:
        with editing(store, account.account_id):  # a camera may be being turned off
            cameras = check_cameras(account.account_id, body.cameras)
            member = store.update_member(account.account_id, member_id, cameras=cameras, pictures=body.pictures)
        if member is None:
            raise HTTPException(404, t("This person no longer has access."))
        log.info("family access changed", extra={"account_id": account.account_id, "member": member_id})
        return {"member": describe(member)}

    @router.post("/api/family/{member_id}/link", dependencies=json_only)
    def new_link(account: Resident, member_id: str, body: LinkInput) -> dict:
        member = find_member(account.account_id, member_id)
        token = family.renew_invite(store, member)
        if token is None:
            raise HTTPException(404, t("This person no longer has access."))
        emailed = body.send_email and email_invite(member, token)
        return {"member": describe(find_member(account.account_id, member_id)), "token": token, "emailed": emailed}

    # DELETE and PATCH can't be sent by a form, and other websites aren't allowed to send them.
    @router.delete("/api/family/{member_id}")
    def remove(account: Resident, member_id: str) -> dict:
        store.remove_member(account.account_id, member_id)
        log.info("family member removed", extra={"account_id": account.account_id, "member": member_id})
        return {"status": "removed"}

    # ── Tasks ───────────────────────────────────────────────────────────────

    def change_task(finding: Finding | None, action: str, by: str) -> family.TaskView:
        if finding is None:
            raise HTTPException(404, t("This is no longer on the list."))
        try:
            view = family.change_task(store, finding, action, by)
        except family.TaskConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        still_linked(finding.account_id)
        log.info("task changed", extra={"account_id": finding.account_id, "finding": finding.id, "action": action})
        return view

    @router.get("/api/tasks")
    def resident_tasks(account: Resident) -> dict:
        """Where each possible obstruction stands, by finding id. Those not listed are open."""
        members = store.list_members(account.account_id)
        ids = {m.member_id for m in members}
        tasks = {t.finding_id: t for t in store.list_tasks(account.account_id)}
        current = [f for f in store.list_findings(account.account_id) if f.id in tasks and not f.ended_ms]
        return {
            "tasks": {f.id: task_json(family.task_view(f, tasks[f.id], ids), None, members) for f in current},
            "helpers": any(m.joined_at for m in members),
        }

    @router.post("/api/tasks", dependencies=json_only)
    def resident_task(account: Resident, body: TaskInput) -> dict:
        finding = store.get_finding(account.account_id, body.finding)
        view = change_task(finding, body.action, family.RESIDENT)
        return task_json(view, None, store.list_members(account.account_id))

    # ── Joining ─────────────────────────────────────────────────────────────

    @router.get("/join", response_class=HTMLResponse)
    def join_page() -> HTMLResponse:
        return render(t("Invitation"), load("join.html"), scripts=["join.js"])

    def invalid() -> HTTPException:
        return HTTPException(404, t("This invitation has already been used or has run out. Ask for a new link."))

    @router.post("/api/join/look", dependencies=json_only)
    def look(request: Request, body: TokenInput, response: Response) -> dict:
        response.headers.update(PRIVATE)
        limiter.check_address(JOIN, request)
        member = family.look_at_invite(store, body.token)
        if member is None:
            raise invalid()
        return {"name": member.name, "home_name": member.home_name, "pictures": member.pictures}

    @router.post("/api/join", dependencies=json_only)
    def join(request: Request, body: JoinInput, response: Response) -> dict:
        response.headers.update(PRIVATE)
        limiter.check_address(JOIN, request)
        try:
            member = family.join(store, request, response, body.token, body.attempt)
        except family.HomesFull as exc:
            text = t("This browser can't show any more homes. Leave one first, or open the link in another browser.")
            raise HTTPException(409, text) from exc
        if member is None:
            raise invalid()
        still_linked(member.account_id)
        remember_language(store, member.account_id, member.member_id)
        log.info("family member joined", extra={"account_id": member.account_id, "member": member.member_id})
        return {"status": "joined", "home": member.member_id}

    # ── The family page ─────────────────────────────────────────────────────

    def shared_finding(member: Member, finding_id: str) -> Finding:
        finding = store.get_finding(member.account_id, finding_id)
        # The same answer for "doesn't exist" and "not shared with you".
        if finding is None or finding.camera not in member.cameras:
            raise HTTPException(404, t("This is no longer on the list."))
        return finding

    @router.get("/shared", response_class=HTMLResponse)
    def shared_page(request: Request) -> HTMLResponse:
        homes = family.current_homes(store, request)
        if not homes:
            return render(t("Signed out"), load("family-signed-out.html"), status=401)
        own = '<p><a href="/">' + t("Go to your own home") + "</a></p>" if current_session(store, request) else ""
        response = render(t("Helping at home"), load("shared.html").replace("{own}", own), scripts=["shared.js"])
        family.renew(store, response, homes)
        return response

    def alert_state(member: Member) -> dict | None:
        """None when this copy of ClearPath can't send email."""
        if not (emails and base_url):
            return None
        return {"email": member.email or "", "every_days": member.alert_days, "confirmed": wants_email(member)}

    @router.get("/api/shared")
    def shared(request: Request, response: Response) -> dict:
        """Every home this person helps in. Those with something to look at come first."""
        response.headers.update(PRIVATE)
        open_homes = family.current_homes(store, request)
        for home in open_homes:
            family.note_seen(store, home.member)
        homes = [shared_home(h.member) for h in open_homes]
        if not homes:
            raise HTTPException(401, t("You no longer have access."))

        def urgency(home: dict) -> tuple[int, str]:
            states = [f["task"]["state"] for f in home["findings"]]
            return (0 if "open" in states else 1 if states else 2, home["home_name"].casefold())

        return {"homes": sorted(homes, key=urgency)}

    def _looked_at(route: WalkingRoute) -> bool:
        watch = store.get_watch(route.account_id, route.camera, route.route_id)
        if watch is None or watch.route_version != route.version:
            return route.updated_at > time.time() - FRESH_SECONDS  # just marked
        return not watch.problem and watch.checked_ms > (time.time() - FRESH_SECONDS) * 1000

    def shared_home(member: Member) -> dict:
        members = store.list_members(member.account_id)
        tasks = {t.finding_id: t for t in store.list_tasks(member.account_id)}
        findings = [f for f in store.list_findings(member.account_id) if f.camera in member.cameras]
        ids = {m.member_id for m in members}
        since = (time.time() - RECENT_SECONDS) * 1000
        places = Places(store, member.account_id)
        return {
            # Whether every route they help with was looked at in the last day. No more than that:
            # when the camera last saw movement says when someone was up.
            "up_to_date": all(_looked_at(r) for r in places.routes if r.camera in member.cameras),
            "id": member.member_id,
            "name": member.name,
            "home_name": member.home_name,
            "pictures": member.pictures,
            "alerts": alert_state(member),
            "findings": [
                {
                    "id": f.id,
                    "first_ms": f.first_ms,
                    "seen_ms": f.seen_ms,
                    "name": f.name,
                    "looks_like": looks_like(f.name),  # a sentence, or ""
                    "where": places.where(f.camera, f.route_id),  # "" when there is only one route
                    "box": f.box if member.pictures else None,
                    "task": task_json(family.task_view(f, tasks.get(f.id), ids), member, members),
                }
                for f in findings
                if not f.ended_ms and not f.doubted
            ],
            "cleared": [
                {"first_ms": f.first_ms, "ended_ms": f.ended_ms, "where": places.where(f.camera, f.route_id)}
                for f in findings
                if f.ended_ms > since and f.ended in ("cleared", "dismissed") and not f.doubted
            ],
        }

    @router.get("/api/shared/picture")
    def shared_picture(member: Family, finding: str) -> Response:
        """The newest picture of one possible obstruction, and nothing else."""
        found = shared_finding(member, finding)
        if not member.pictures or found.ended_ms:
            raise HTTPException(404, t("This picture isn't available."))
        content = images.get_picture(member.account_id, found.camera, found.seen_ms) if images else None
        if content is None:
            raise HTTPException(404, t("This picture isn't available."))
        return Response(content, media_type="image/jpeg", headers=PRIVATE)

    @router.post("/api/shared/tasks", dependencies=json_only)
    def family_task(member: Family, body: TaskInput) -> dict:
        view = change_task(shared_finding(member, body.finding), body.action, member.member_id)
        return task_json(view, member, store.list_members(member.account_id))

    @router.put("/api/shared/alerts", dependencies=json_only)
    def set_alerts(request: Request, member: Family, body: AlertInput) -> dict:
        ids = member.account_id, member.member_id
        if not body.every_days:
            return {"alerts": alert_state(save_member(store.update_member(*ids, alert_days=0)))}
        if not (emails and base_url):
            raise HTTPException(503, t("Email isn't set up for ClearPath yet."))
        address = clean_address(body.email)
        if address is None:
            raise HTTPException(422, t("That email address doesn't look right."))
        changes: dict = {"alert_days": body.every_days, "email": address}
        confirmed = {h.member.alert_confirmed for h in family.current_homes(store, request)}
        if address in confirmed:  # here, or in another home this person helps in
            changes |= {"alert_confirmed": address, "alert_key": member.alert_key or secrets.token_urlsafe(24)}
            return {"alerts": alert_state(save_member(store.update_member(*ids, **changes)))}
        # The resident typed this address, or this person just did. Either could have a typo, so ask first.
        # A new key makes links sent to any earlier address stop working.
        if is_sample(member.account_id):
            raise HTTPException(409, t(NO_EMAILS))
        if not may_email(member.account_id):
            raise HTTPException(429, t("That's a lot of emails for one day. Please try again tomorrow."))
        changes |= {"alert_confirmed": None, "alert_key": secrets.token_urlsafe(24)}
        member = save_member(store.update_member(*ids, **changes))
        sent = emails.send(
            compose(
                address,
                t("Confirm your ClearPath alerts"),
                [t("Do you want an email when something may be in the way in {home}'s home?", home=member.home_name)],
                button=(t("Confirm"), family_link(base_url, "/shared/alerts/confirm", member)),
                after_button=[t("If you didn't ask for this, you can ignore this email and you won't get any more.")],
                site=base_url,
            )
        )
        if not sent:
            store.update_member(*ids, alert_days=0)
            raise HTTPException(502, t("The email couldn't be sent. Please check the address, or try again later."))
        return {"alerts": alert_state(member)}

    def save_member(member: Member | None) -> Member:
        if member is None:
            raise HTTPException(401, t("You no longer have access."))
        return member

    # From links in emails. Opening one changes nothing, because mail filters open links before people do.

    def from_email(a: str) -> Member | None:
        parts = family.unpack(a, 2)
        member = store.get_member(parts[0], parts[1]) if parts else None
        if not parts or not member or not member.alert_key or store.get_linked(member.account_id) is None:
            return None
        return member if secrets.compare_digest(parts[2].encode(), member.alert_key.encode()) else None

    def note_page(title: str, text: str, form: str = "", status: int = 200) -> HTMLResponse:
        body = f'<section class="card"><h1>{html_lib.escape(title)}</h1><p>{html_lib.escape(text)}</p>{form}</section>'
        return render(title, body, status=status)

    def old_link() -> HTMLResponse:
        return note_page(t("This link doesn't work any more"), t("You can change your emails in ClearPath."), status=404)

    def ask(a: str, action: str, title: str, text: str, label: str) -> HTMLResponse:
        address = html_lib.escape(f"/shared/alerts/{action}?a={a}")
        form = f'<form method="post" action="{address}"><div class="actions"><button>{label}</button></div></form>'
        return note_page(title, text, form)

    @router.get("/shared/alerts/confirm", response_class=HTMLResponse)
    def confirm_page(a: str = "") -> HTMLResponse:
        member = from_email(a)
        if member is None or not member.email:
            return old_link()
        text = t(
            "ClearPath will email {address} when something may be in the way in {home}'s home.",
            address=mask_email(member.email),
            home=member.home_name,
        )
        return ask(a, "confirm", t("Turn on email alerts?"), text, t("Turn on"))

    @router.post("/shared/alerts/confirm", response_class=HTMLResponse)
    def confirm(a: str = "") -> HTMLResponse:
        member = from_email(a)
        if member is None or not member.alert_days:
            return old_link()
        store.update_member(member.account_id, member.member_id, alert_confirmed=member.email)
        return note_page(
            t("Email alerts are on"), f"{t(FREQUENCIES[member.alert_days])}. {t('Every email has a link to stop them.')}"
        )

    @router.get("/shared/alerts/stop", response_class=HTMLResponse)
    def stop_page(a: str = "") -> HTMLResponse:
        if from_email(a) is None:
            return old_link()
        return ask(
            a, "stop", t("Stop these emails?"), t("You can still open ClearPath to see how things are."), t("Stop the emails")
        )

    @router.post("/shared/alerts/stop", response_class=HTMLResponse)
    def stop(a: str = "") -> HTMLResponse:
        member = from_email(a)
        if member is None:
            return old_link()
        store.update_member(member.account_id, member.member_id, alert_days=0)
        return note_page(t("Email alerts are off"), t("ClearPath won't email you about possible obstructions any more."))

    @router.post("/api/shared/leave", dependencies=json_only)
    def leave(request: Request, member: Family, response: Response) -> dict:
        family.leave(store, request, response, member)
        log.info("family member left", extra={"account_id": member.account_id, "member": member.member_id})
        return {"status": "left"}

    @router.post("/shared/sign-out")
    def family_sign_out(request: Request) -> Response:
        response = RedirectResponse("/shared", status_code=303)
        family.sign_out(store, response, family.current_homes(store, request))
        return response

    return router


def task_json(view: family.TaskView, viewer: Member | None, members: list[Member]) -> dict:
    """A task as one person sees it. `viewer` is None for the resident."""
    viewer_id = viewer.member_id if viewer else family.RESIDENT
    names = {m.member_id: m.name for m in members}
    if view.by is None:
        by = None
    elif view.by == viewer_id:
        by = t("You")
    elif view.by == family.RESIDENT:
        by = viewer.home_name  # only someone else can get here
    else:
        by = names.get(view.by) or t("Someone who no longer has access")
    return {
        "state": view.state,
        "by": by,
        "yours": view.by == viewer_id,
        "at_ms": view.at_ms,
        "seen_again": view.seen_again,
    }
