"""Guided setup: a welcome, three steps with a progress bar, and a finish.

  GET /setup        what the steps are, and where to start
  GET /setup/done   what is set up now, and what else there is

The steps are the ordinary /routes and /alerts pages. A cookie says that someone is in setup, and
then pages.render puts the progress bar above them and hides the menu. Opening the home page or
finishing ends it. Nothing is stored about setup itself: what's done is read from the route and alerts.
"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from .i18n import t
from .pages import NAV, SETUP_COOKIE, icon, load, render, signed_out
from .sessions import current_session, renew
from .store import Store


def leave_setup(response) -> None:
    response.delete_cookie(SETUP_COOKIE, path="/", secure=True, httponly=True, samesite="lax")


def _done(done: bool, yes: str, no: str, link: str, action: str) -> str:
    if done:
        return f'<li>{icon("check")}<span>{yes}</span></li>'
    return f'<li class="todo">{icon("alert")}<span>{no} <a href="{link}">{action}</a></span></li>'


def create_router(store: Store) -> APIRouter:
    router = APIRouter()

    @router.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        has_route = bool(store.list_routes(session.account.account_id))
        body = load("setup.html").replace("{start}", "/alerts" if has_route else "/routes")
        body = body.replace("{label}", t("Continue with alerts") if has_route else t("Start"))
        body = body.replace("{done}", ' class="done"' if has_route else "")
        response = render(t("Set up ClearPath"), body if has_route else body + load("sample-offer.html"))
        # Until the browser closes, so an unfinished setup doesn't follow anyone around.
        response.set_cookie(SETUP_COOKIE, "1", path="/", secure=True, httponly=True, samesite="lax")
        renew(store, response, session)
        return response

    @router.get("/setup/done", response_class=HTMLResponse)
    def done_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        account_id = session.account.account_id
        alerts = store.get_alerts(account_id)
        has_route = bool(store.list_routes(account_id))
        items = _done(
            has_route, t("Your walking route is marked."), t("Your walking route isn't marked yet."), "/setup", t("Mark it")
        )
        items += _done(
            bool(alerts and alerts.enabled), t("Email alerts are on."), t("Email alerts are off."), "/alerts", t("Turn them on")
        )
        title = t("You're all set") if has_route else t("Almost there")
        body = load("setup-done.html").replace("{title}", title).replace("{items}", items)
        body = body.replace("{kind}", "clear" if has_route else "").replace("{badge}", icon("check" if has_route else "route"))
        response = render(title, body, nav=NAV)
        leave_setup(response)
        return response

    return router
