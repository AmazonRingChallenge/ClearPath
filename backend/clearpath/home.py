"""The home, history and settings pages.

  GET  /             how the route is now, or what ClearPath is for someone who isn't signed in
  GET  /history      what was flagged, day by day
  GET  /settings     the other settings pages, the account, signing out
  GET  /api/history
  GET  /api/changes  one value that changes when anything on the home page would (live.js)
"""

import hashlib
import html
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from .family import current_homes
from .i18n import t
from .pages import NAV, PRIVATE, icon, load, render, settings_list, signed_out
from .places import Places
from .sessions import Session, current_session, renew, session_required
from .setup import leave_setup
from .store import FINDING_DAYS, Store
from .things import phrase


def create_router(store: Store) -> APIRouter:
    router = APIRouter()

    def show(request: Request, title: str, body: str, active: str, scripts: list[str], wide: bool = False) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(title, body, active=active, nav=NAV, scripts=scripts, wide=wide)
        renew(store, response, session)
        return response

    @router.get("/", response_class=HTMLResponse)
    def home_page(request: Request) -> Response:
        if current_session(store, request) is None:
            if current_homes(store, request):
                return RedirectResponse("/shared", status_code=303)
            return render(t("A clear path through home"), load("welcome.html"), wide=True)
        homes = len(current_homes(store, request))
        label = t("The home you help with") if homes == 1 else t("The {count} homes you help with", count=homes)
        helping = f'<p><a class="button secondary" href="/shared">{icon("family")}{label}</a></p>' if homes else ""
        body = load("home.html").replace("{helping}", helping)
        response = show(request, t("Home"), body, "home", ["home.js"], wide=True)
        leave_setup(response)
        return response

    @router.get("/history", response_class=HTMLResponse)
    def history_page(request: Request) -> HTMLResponse:
        history = load("history.html").replace("{days}", str(FINDING_DAYS))
        return show(request, t("History"), history, "history", ["history.js"], wide=True)

    @router.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        account = html.escape(session.account.account_identifier) if session else ""
        body = load("settings.html").replace("{links}", settings_list(request)).replace("{account}", account)
        return show(request, t("Settings"), body, "settings", [])

    @router.get("/api/history")
    def history_data(session: Annotated[Session, Depends(session_required(store))], response: Response) -> dict:
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        places = Places(store, account_id)
        watched = [r.first_saved_at or r.updated_at for r in places.routes]
        return {
            "since_ms": min(watched) * 1000 if watched else None,  # when watching began
            "findings": [
                {
                    "id": f.id,
                    "camera": f.camera,
                    "route": f.route_id,
                    "where": places.where(f.camera, f.route_id),  # "" when there is only one route
                    "box": f.box,
                    "first_ms": f.first_ms,
                    "flagged_ms": f.flagged_ms,
                    "seen_ms": f.seen_ms,
                    "ended_ms": f.ended_ms or None,
                    "ended": f.ended,
                    "name": f.name,
                    "phrase": phrase(f.name),
                }
                for f in store.list_findings(account_id)
            ]
        }

    @router.get("/api/changes")
    def changes(session: Annotated[Session, Depends(session_required(store))], response: Response) -> dict:
        """Cheap enough to ask every few seconds: no pictures are listed or read."""
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        routes = store.list_routes(account_id)
        state = [
            routes,
            [store.get_watch(account_id, r.camera, r.route_id) for r in routes],
            sorted(store.list_cameras(account_id), key=lambda c: c.camera),
            store.list_findings(account_id),
            store.list_lessons(account_id),
            sorted(store.list_tasks(account_id), key=lambda t: t.finding_id),
            [(m.member_id, m.name, bool(m.joined_at)) for m in store.list_members(account_id)],
        ]
        return {"version": hashlib.sha256(repr(state).encode()).hexdigest()[:16]}

    return router
