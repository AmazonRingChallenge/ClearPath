"""Deleting the account from inside ClearPath, which Ring requires.

  GET  /account/delete    what will be deleted, and a box to tick
  POST /account/delete    delete it all now (deletion.py)
  GET  /account/deleted   the confirmation, found by the reference it was given

Only the resident can do this. The account comes from their sign-in, never from the request.
The cookie is SameSite=Lax, so another website can't send the form for them.
"""

from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .deletion import delete_on_request
from .events import EventQueue
from .i18n import later, t
from .images import ImageStore
from .pages import NAV, icon, load, render, signed_out
from .ring_client import RingClient
from .sessions import clear_cookie, current_session
from .store import Store

log = logging.getLogger(__name__)

# Where Ring says to send people who want to remove an app.
RING_APPS_URL = "https://account.ring.com/account/integrations"
MONTHS = (
    later("January"),
    later("February"),
    later("March"),
    later("April"),
    later("May"),
    later("June"),
    later("July"),
    later("August"),
    later("September"),
    later("October"),
    later("November"),
    later("December"),
)
_REFERENCE = re.compile(r"CP-[0-9A-F]{12}")


def _when(epoch: int) -> str:
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    return t(
        "{month} {day}, {year} at {time} UTC",
        month=t(MONTHS[moment.month - 1]),
        day=moment.day,
        year=moment.year,
        time=f"{moment:%H:%M}",
    )


def create_router(store: Store, images: ImageStore | None, queue: EventQueue, ring: RingClient) -> APIRouter:
    router = APIRouter()

    def ask(account: str, status: int = 200, problem: str = "") -> HTMLResponse:
        message = f'<p class="note bad" role="alert">{html.escape(problem)}</p>' if problem else ""
        body = load("account-delete.html").replace("{check}", icon("check")).replace("{account}", html.escape(account)).replace("{message}", message)
        return render(t("Delete account"), body, active="settings", nav=NAV, status=status)

    @router.get("/account/delete", response_class=HTMLResponse)
    def delete_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        return ask(session.account.account_identifier) if session else signed_out()

    @router.post("/account/delete")
    def delete_account(request: Request, confirm: str = Form(default="")) -> Response:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        account = session.account
        if confirm != "yes":
            return ask(account.account_identifier, 400, t("Nothing was deleted. Tick the box first, then press Delete."))
        try:
            reference = delete_on_request(store, images, queue, ring, account.account_id)
        except Exception:
            log.exception("deletion could not start")
            return ask(
                account.account_identifier, 503, t("Something went wrong and nothing was deleted. Please try again.")
            )
        response = RedirectResponse(f"/account/deleted?reference={reference}", status_code=303)
        clear_cookie(response)
        return response

    @router.get("/account/deleted", response_class=HTMLResponse)
    def deleted_page(reference: str = "") -> HTMLResponse:
        entry = store.get_deletion(reference) if _REFERENCE.fullmatch(reference) else None
        if entry is None:
            body = f"<h1>{t("We can't find that deletion")}</h1><p>{t('Check the reference and try again.')}</p>"
            return render(t("Not found"), body, status=404)
        if entry.completed_at:
            title = t("Your account is deleted")
            detail = t("Everything was deleted on {date}.", date=_when(entry.completed_at))
        else:
            title = t("Your account is being deleted")
            detail = t("This is taking longer than usual. It will finish by itself. Reload this page in a few minutes to check.")
            if time.time() - entry.requested_at > 60 * 60:
                log.error("a deletion has not finished after an hour", extra={"reference": reference})
        body = load("account-deleted.html").replace("{title}", title).replace("{detail}", detail).replace("{reference}", reference)
        body = body.replace("{tone}", "" if entry.completed_at else " attention").replace("{ring_url}", RING_APPS_URL)
        return render(title, body)

    return router
