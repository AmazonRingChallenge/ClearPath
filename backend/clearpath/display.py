"""How ClearPath looks on this device, and putting it on the home screen.

  GET  /display               text size, light or dark, simple view
  POST /display
  POST /language             English, Spanish and so on (i18n.py)
  GET  /install               how to add ClearPath to a phone's home screen
  GET  /manifest.webmanifest  what the phone needs to do that

None of these need a sign-in: family and people who aren't connected yet use them too. The choices
are only about looks, so they're in a cookie on the device and never on the server. The server sets
the cookie because Safari deletes the ones that scripts set after 7 days.
"""

import html

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .family import current_family_session, current_homes
from .i18n import LANGUAGES, YEAR, current_language, keep_on_device, later, remember_language, set_language, t
from .pages import NAV, THEME_COLORS, VIEW_COOKIE, current_view, load, page_exists, read_view, render
from .sessions import current_session
from .store import RESIDENT_ID, Store

CHOICES = (
    ("text", later("Text size"), (("normal", later("Normal"), ""), ("large", later("Large"), ""), ("largest", later("Largest"), ""))),
    ("theme", later("Colors"), (("dark", later("Dark"), ""), ("light", later("Light"), later("Dark text on a light page")))),
    (
        "layout",
        later("Home page"),
        (
            ("full", later("Everything"), later("The status, pictures, recent history and the menu")),
            ("simple", later("Simple view"), later("One big status and one big button, without the menu")),
        ),
    ),
)

MANIFEST = {
    "id": "/",
    "name": "ClearPath",
    "short_name": "ClearPath",
    "description": later("Points out possible obstructions on the walking routes at home."),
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
            f'<span>{t(label)}{f"""<span class="hint">{t(hint)}</span>""" if hint else ""}</span></label>'
            for value, label, hint in options
        )
        parts.append(_card(t(legend), rows))
    return "".join(parts)


def _card(legend: str, rows: str) -> str:
    return f'<fieldset class="card"><legend class="visually-hidden">{legend}</legend><h2 aria-hidden="true">{legend}</h2>{rows}</fieldset>'


def _language_form() -> str:
    """Its own form, because the whole page changes with it."""
    rows = "".join(
        f'<label class="choice"><input type="radio" name="language" value="{code}"{" checked" if code == current_language() else ""}>'
        f'<span lang="{code}">{name}</span></label>'
        for code, name in LANGUAGES.items()
    )
    hint = f'<p class="hint">{t("Your emails and notifications from ClearPath use this language too.")}</p>'
    return (
        f'<form method="post" action="/language" class="languages"><input type="hidden" name="back" value="/display">{_card(t("Language"), rows + hint)}'
        f'<noscript><div class="actions"><button>{t("Save")}</button></div></noscript></form>'
    )


def create_router(store: Store) -> APIRouter:
    router = APIRouter()

    @router.get("/display", response_class=HTMLResponse)
    def display_page(request: Request) -> HTMLResponse:
        nav = NAV if current_session(store, request) else ()
        body = load("display.html").replace("{language}", _language_form()).replace("{fields}", _fields())
        return render(t("Display"), body, active="settings", nav=nav, scripts=["display.js"])

    @router.post("/display")
    def save_display(theme: str = Form(default=""), text: str = Form(default=""), layout: str = Form(default="")) -> Response:
        response = RedirectResponse("/display", status_code=303)
        cookie = read_view(f"{theme}.{text}.{layout}").cookie
        response.set_cookie(VIEW_COOKIE, cookie, max_age=YEAR, path="/", secure=True, httponly=True, samesite="lax")
        return response

    @router.post("/language")
    def save_language(request: Request, language: str = Form(default=""), back: str = Form(default="/")) -> Response:
        # Only a page of ours, never another website.
        ours = back.startswith("/") and not back.startswith("//") and "\\" not in back and back.isprintable()
        response = RedirectResponse(back if ours else "/", status_code=303)
        if language in LANGUAGES:
            set_language(language)
            keep_on_device(response, language)
            if session := current_session(store, request):
                remember_language(store, session.account.account_id, RESIDENT_ID, picked=True)
            for home in current_homes(store, request):
                remember_language(store, home.member.account_id, home.member.member_id, picked=True)
        return response

    @router.get("/install", response_class=HTMLResponse)
    def install_page(request: Request) -> HTMLResponse:
        resident = current_session(store, request)
        # The app on an iPhone has its own sign-in, separate from Safari's.
        code_page = "/device-code" if resident else "/shared/device-code" if current_family_session(store, request) else ""
        code = ""
        if code_page and page_exists(request, code_page):
            code = (
                f"<p>{t('The first time you open the app, it may ask you to sign in. Get a sign-in code here and type it in the app.')}</p>"
                f'<p><a href="{code_page}">{t("Get a sign-in code")}</a></p>'
            )
        body = load("install.html").replace("{code}", code)
        return render(t("Put ClearPath on your phone"), body, active="settings", nav=NAV if resident else (), scripts=["install.js"])

    @router.get("/manifest.webmanifest")
    def manifest() -> JSONResponse:
        content = {**MANIFEST, "description": t(MANIFEST["description"]), "lang": current_language()}
        return JSONResponse(content, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})

    return router
