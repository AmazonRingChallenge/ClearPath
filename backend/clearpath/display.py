"""How ClearPath looks on this device, and putting it on the home screen.

  GET  /display               text size, light or dark, simple view
  POST /display
  GET  /install               how to add ClearPath to a phone's home screen
  GET  /manifest.webmanifest  what the phone needs to do that

None of these need a sign-in: family and people who aren't connected yet use them too. The choices
are only about looks, so they're in a cookie on the device and never on the server. The server sets
the cookie because Safari deletes the ones that scripts set after 7 days.
"""

import html

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .family import current_family_session
from .pages import NAV, THEME_COLORS, VIEW_COOKIE, current_view, load, page_exists, read_view, render
from .sessions import current_session
from .store import Store

YEAR = 365 * 24 * 60 * 60

CHOICES = (
    ("text", "Text size", (("normal", "Normal", ""), ("large", "Large", ""), ("largest", "Largest", ""))),
    ("theme", "Colors", (("dark", "Dark", ""), ("light", "Light", "Dark text on a light page"))),
    (
        "layout",
        "Home page",
        (
            ("full", "Everything", "The status, pictures, recent history and the menu"),
            ("simple", "Simple view", "One big status and one big button, without the menu"),
        ),
    ),
)

MANIFEST = {
    "id": "/",
    "name": "ClearPath",
    "short_name": "ClearPath",
    "description": "Points out possible obstructions on the walking routes at home.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": THEME_COLORS["dark"],
    "theme_color": THEME_COLORS["dark"],
    # The mark sits well inside the middle, so Android can crop the same picture to any shape.
    "icons": [
        {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


def _fields() -> str:
    view = current_view()
    parts = []
    for name, legend, options in CHOICES:
        rows = "".join(
            f'<label class="choice"><input type="radio" name="{name}" value="{value}"'
            f'{" checked" if getattr(view, name) == value else ""}>'
            f'<span>{html.escape(label)}{f"""<span class="hint">{html.escape(hint)}</span>""" if hint else ""}</span></label>'
            for value, label, hint in options
        )
        parts.append(f'<fieldset class="card"><legend class="visually-hidden">{legend}</legend><h2 aria-hidden="true">{legend}</h2>{rows}</fieldset>')
    return "".join(parts)


def create_router(store: Store) -> APIRouter:
    router = APIRouter()
    display, install = load("display.html"), load("install.html")

    @router.get("/display", response_class=HTMLResponse)
    def display_page(request: Request) -> HTMLResponse:
        nav = NAV if current_session(store, request) else ()
        return render("Display", display.replace("{fields}", _fields()), active="settings", nav=nav, scripts=["display.js"])

    @router.post("/display")
    def save_display(theme: str = Form(default=""), text: str = Form(default=""), layout: str = Form(default="")) -> Response:
        response = RedirectResponse("/display", status_code=303)
        cookie = read_view(f"{theme}.{text}.{layout}").cookie
        response.set_cookie(VIEW_COOKIE, cookie, max_age=YEAR, path="/", secure=True, httponly=True, samesite="lax")
        return response

    @router.get("/install", response_class=HTMLResponse)
    def install_page(request: Request) -> HTMLResponse:
        resident = current_session(store, request)
        # The app on an iPhone has its own sign-in, separate from Safari's.
        code_page = "/device-code" if resident else "/shared/device-code" if current_family_session(store, request) else ""
        code = ""
        if code_page and page_exists(request, code_page):
            code = (
                "<p>The first time you open the app, it may ask you to sign in. "
                f'<a href="{code_page}">Get a sign-in code</a> here and type it in the app.</p>'
            )
        body = install.replace("{code}", code)
        return render("Put ClearPath on your phone", body, active="settings", nav=NAV if resident else (), scripts=["install.js"])

    @router.get("/manifest.webmanifest")
    def manifest() -> JSONResponse:
        return JSONResponse(MANIFEST, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})

    return router
