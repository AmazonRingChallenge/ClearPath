"""The home, history and settings pages.

  GET  /             how the route is now, or what ClearPath is for someone who isn't signed in
  GET  /history      what was flagged, day by day
  GET  /settings     the other settings pages, the account, signing out
  GET  /api/history
"""

import html
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from .family import current_family_session
from .pages import NAV, PRIVATE, load, render, settings_list, signed_out
from .sessions import Session, current_session, renew, session_required
from .store import FINDING_DAYS, Store


def create_router(store: Store) -> APIRouter:
    router = APIRouter()
    welcome, home, settings = load("welcome.html"), load("home.html"), load("settings.html")
    history = load("history.html").replace("{days}", str(FINDING_DAYS))

    def show(request: Request, title: str, body: str, active: str, scripts: list[str]) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(title, body, active=active, nav=NAV, scripts=scripts)
        renew(store, response, session)
        return response

    @router.get("/", response_class=HTMLResponse)
    def home_page(request: Request) -> Response:
        if current_session(store, request) is None:
            if current_family_session(store, request):
                return RedirectResponse("/shared", status_code=303)
            return render("A clear path through home", welcome)
        return show(request, "Home", home, "home", ["home.js"])

    @router.get("/history", response_class=HTMLResponse)
    def history_page(request: Request) -> HTMLResponse:
        return show(request, "History", history, "history", ["history.js"])

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        account = html.escape(session.account.account_identifier) if session else ""
        body = settings.replace("{links}", settings_list(request)).replace("{account}", account)
        return show(request, "Settings", body, "settings", [])

    @router.get("/api/history")
    def history_data(session: Annotated[Session, Depends(session_required(store))], response: Response) -> dict:
        response.headers.update(PRIVATE)
        return {
            "findings": [
                {
                    "id": f.id,
                    "camera": f.camera,
                    "box": f.box,
                    "first_ms": f.first_ms,
                    "flagged_ms": f.flagged_ms,
                    "seen_ms": f.seen_ms,
                    "ended_ms": f.ended_ms or None,
                    "ended": f.ended,
                }
                for f in store.list_findings(session.account.account_id)
            ]
        }

    return router
