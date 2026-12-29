"""The look every ClearPath page shares: head, navigation, footer and security headers.

A page is a fragment of HTML in templates/ (only what goes inside <main>), shown with

    render("History", load("history.html"), active="history", nav=NAV, scripts=["history.js"])

Text in a template goes in [[double brackets]], and in code through t(), so it can be shown in other
languages (i18n.py). load() translates, so call it for each request.

Styles are in static/app.css, icons in static/icons.svg (`icon("bell")` here, `icon` in app.js).

The Settings page lists each page in SETTINGS that the app really has, so a new page (alerts,
family, account) shows up there as soon as its address exists. Render it with active="settings".

Colours, text size and simple view are each person's choice on that device (display.py). They are in
a cookie, which ViewMiddleware reads, so render() applies them to every page without being told.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import cookie_parser
from starlette.routing import Match

from .emails import NOT_MEDICAL
from .i18n import COOKIE as LANGUAGE_COOKIE
from .i18n import DEFAULT, LANGUAGES, current_language, later, pick_language, set_language, t
from .sessions import in_sample

STATIC_DIR = Path(__file__).parent / "static"
TEMPLATE_DIR = Path(__file__).parent / "templates"

# Changes with every release, so browsers never mix an old script with a new page.
_VERSION = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(STATIC_DIR.iterdir()) if p.is_file())).hexdigest()[:12]

PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
PAGE_HEADERS = {
    **PRIVATE,
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; "
        "manifest-src 'self'; worker-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}


class _StaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"  # keep a copy, but ask whether it's still current
        return response


static_files = _StaticFiles(directory=STATIC_DIR)


@dataclass(frozen=True)
class Link:
    name: str  # what a page passes as `active`
    href: str
    label: str
    icon: str
    text: str = ""  # one line about it, on the Settings page


# The main navigation. Keep it to four: they have to fit across a phone in large type.
NAV = [
    Link("home", "/", later("Home"), "home"),
    Link("route", "/routes", later("Route"), "route"),
    Link("history", "/history", later("History"), "history"),
    Link("settings", "/settings", later("Settings"), "settings"),
]

# The Settings page, in order. A page that doesn't exist yet isn't shown.
SETTINGS = [
    Link("alerts", "/alerts", later("Email alerts"), "bell", later("Who gets an email, and when")),
    Link("notifications", "/notifications", later("Phone and reminders"), "history", later("Notifications, bedtime check, weekly summary, family turns")),
    Link("family", "/family", later("Family"), "family", later("People who can help keep the route clear")),
    Link("learned", "/learned", later("What ClearPath has learned"), "check", later("Mistakes you pointed out, and how to undo them")),
    Link("ai", "/ai", later("AI check"), "check", later("A second look before ClearPath alerts you")),
    Link("display", "/display", later("Display"), "display", later("Language, text size, light or dark, and simple view")),
    Link("install", "/install", later("Put ClearPath on your phone"), "phone", later("Open it from your home screen, like any app")),
    Link("delete", "/account/delete", later("Delete account"), "account", later("Remove ClearPath and everything it has saved")),
]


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


# ── The way back ───────────────────────────────────────────────────────────

# Where Back goes, at the top of each page: always one page up, so it's the same however someone got there.
# Phones that open ClearPath from the home screen have no back button of their own. A page made of several
# steps takes this same link over for the step it's on (setBack in app.js).
PARENTS = {
    **{link.href: "/" for link in NAV[1:]},
    **{link.href: "/settings" for link in SETTINGS},
    "/setup": "/",
    "/code": "/",
    "/device-code": "/notifications",
    "/privacy": "/",
    "/terms": "/",
    "/support": "/",
    "/week": "/notifications",
    "/shared/notifications": "/shared",
    "/shared/device-code": "/shared",
    "/shared/week": "/shared/notifications",
}
SETUP_PARENTS = {"/routes": "/setup", "/alerts": "/routes", "/notifications": "/alerts"}
_NAMES = {"/": later("Home"), **{link.href: link.label for link in (*NAV, *SETTINGS)}}


def _back(view: View, active: str | None, resident: bool) -> str:
    if view.in_setup and view.path in SETUP_PARENTS:
        parent = SETUP_PARENTS[view.path]
    else:
        # A form that answers at its own address, such as /alerts/code, belongs to Settings too.
        parent = PARENTS.get(view.path, "/settings" if active == "settings" and resident else None)
    if parent is None:
        return ""
    if parent == "/settings" and not resident:
        parent = "/"  # /display and /install are for everyone, Settings isn't
    name = _NAMES.get(parent)
    label = t("Back to {page}", page=t(name)) if name and not view.in_setup else t("Back")
    # Which home, for someone who helps in several. The page with all of them has it after the #.
    if parent.startswith("/shared") and (home := parse_qs(view.address.partition("?")[2]).get("home")):
        parent += ("#" if parent == "/shared" else "?home=") + quote(home[0], safe="")
    return f'<a class="back" id="page-back" href="{html.escape(parent)}">{icon("back")}<span>{label}</span></a>'


# ── How this device shows ClearPath ────────────────────────────────────────

VIEW_COOKIE = "clearpath-view"
SETUP_COOKIE = "clearpath-setup"  # there while someone goes through guided setup (setup.py)
THEMES, TEXT_SIZES, LAYOUTS = ("dark", "light"), ("normal", "large", "largest"), ("full", "simple")
THEME_COLORS = {"dark": "#141517", "light": "#f0f1f3"}


@dataclass(frozen=True)
class View:
    theme: str = THEMES[0]
    text: str = TEXT_SIZES[0]
    layout: str = LAYOUTS[0]
    in_setup: bool = False
    path: str = ""
    address: str = "/"  # with what's after the ?, for coming back to this page

    @property
    def cookie(self) -> str:
        return f"{self.theme}.{self.text}.{self.layout}"


def read_view(cookie: str) -> View:
    """Anything unknown, such as a choice from an older version, falls back to the usual look."""
    parts = [*cookie.split("."), "", "", ""]
    chosen = [part if part in known else known[0] for part, known in zip(parts, (THEMES, TEXT_SIZES, LAYOUTS), strict=False)]
    return View(*chosen)


_view: ContextVar[View] = ContextVar("view", default=View())  # noqa: B039 (it is frozen)


def current_view() -> View:
    return _view.get()


class ViewMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            header = "; ".join(v.decode("latin-1") for k, v in scope["headers"] if k == b"cookie")
            cookies = cookie_parser(header)
            view = read_view(cookies.get(VIEW_COOKIE, ""))
            address = "/"
            if scope["method"] == "GET":
                query = scope["query_string"].decode("latin-1")
                address = quote(scope["path"]) + (f"?{query}" if query else "")
            _view.set(replace(view, in_setup=SETUP_COOKIE in cookies, path=scope["path"], address=address))
            accept = ",".join(v.decode("latin-1") for k, v in scope["headers"] if k == b"accept-language")
            set_language(pick_language(cookies.get(LANGUAGE_COOKIE, ""), accept))
        await self.app(scope, receive, send)


# ── Guided setup ───────────────────────────────────────────────────────────

SETUP_STEPS = (later("Choose a picture"), later("Draw your route"), later("Turn on alerts"))
# Setup uses the real pages, with a bar above them. setup.js moves it from step 1 to 2 on /routes.
SETUP_PAGES = {"/routes": 1, "/alerts": 3, "/notifications": 3}


def _setup_bar(step: int) -> str:
    names = [" class=done" if i < step else " class=now aria-current=step" if i == step else "" for i in (1, 2, 3)]
    items = "".join(f"<li{state}>{t(name)}</li>" for state, name in zip(names, SETUP_STEPS, strict=False))
    return f"""<div class="setup" id="setup">
<div class="setup-top"><p id="setup-step">{t("Step {step} of 3", step=step)}</p><a href="/">{t("Finish later")}</a></div>
<ol>{items}</ol></div>"""


_SETUP_NEXT = """<div class="card attention" id="setup-next" hidden><h2>[[Your route is saved]]</h2>
<p>[[One step left: choose how ClearPath tells you when something may be in the way.]]</p>
<div class="actions"><a class="button" href="/alerts">[[Go to alerts]]</a></div></div>"""
_SETUP_END = """<section class="card"><h2>[[Finish setup]]</h2>
<p>[[You can change your alerts at any time in Settings.]]</p>
<div class="actions"><a class="button secondary" href="/setup/done">[[Finish]]</a></div></section>"""


def icon(name: str) -> str:
    return f'<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#{name}"/></svg>'


def translated(page: str) -> str:
    """Our own HTML, with everything in [[brackets]] in the current language. Fill in values afterwards."""
    return re.sub(r"\[\[(.+?)\]\]", lambda m: t(" ".join(m[1].split())), page, flags=re.DOTALL)


@lru_cache(maxsize=None)
def _load(name: str, language: str) -> str:
    return translated((TEMPLATE_DIR / name).read_text(encoding="utf-8"))


def load(name: str) -> str:
    """A template in the current language."""
    return _load(name, current_language())


def _nav(links: Sequence[Link], active: str | None) -> str:
    items = "".join(
        f'<a href="{link.href}"{" aria-current=page" if link.name == active else ""}>{icon(link.icon)}{t(link.label)}</a>'
        for link in links
    )
    return f'<nav class="tabs" aria-label="{t("Main menu")}">{items}</nav>'


def _languages() -> str:
    """At the bottom of every page, so someone who can't read this language finds the way to theirs."""
    buttons = "".join(
        f'<button class="link" name="language" value="{code}" lang="{code}">{name}</button>'
        for code, name in LANGUAGES.items()
        if code != current_language()
    )
    back = html.escape(current_view().address)
    return f'<form method="post" action="/language" class="languages"><input type="hidden" name="back" value="{back}">{buttons}</form>'


def render(
    title: str,
    body: str,
    *,
    active: str | None = None,
    nav: Sequence[Link] = (),
    scripts: Sequence[str] = (),
    status: int = 200,
    wide: bool = False,
) -> HTMLResponse:
    """`body` is trusted HTML: escape anything that came from a person or from Ring.
    Pass nav=NAV on the resident's pages. Without it there is only the ClearPath name at the top.
    `wide` is for pages whose content uses <div class="columns"> on a computer."""
    view = current_view()
    before = after = way_back = ""
    resident = " data-resident" if nav else ""  # for tidy.js
    back = "" if status == 401 else _back(view, active, bool(nav))  # signed out: there is nothing to go back to
    if nav and view.in_setup and (step := SETUP_PAGES.get(view.path)):
        nav = ()  # nothing to wander off to; "Finish later" is the way out
        before = _setup_bar(step) + (translated(_SETUP_NEXT) if step < 3 else "")
        after = translated(_SETUP_END) if step == 3 else ""
        scripts = ("setup.js", *scripts)
    elif nav and view.layout == "simple":
        nav = ()
        way_back = "" if active == "home" else f'<a class="button secondary" href="/">{icon("home")}{t("Home")}</a>'
    classes = " ".join(name for name, on in (("has-tabs", nav), ("wide", wide)) if on)
    script_tags = "".join(f'<script type="module" src="/static/{name}?v={_VERSION}"></script>' for name in ("effects.js", "language.js", "tidy.js", *scripts))
    # Someone in a sample home can also help in a real one, on pages of its own.
    banner = "" if view.path.startswith(("/shared", "/join")) or not in_sample() else _sample_banner()
    if (language := current_language()) != DEFAULT:  # so app.js doesn't have to wait long for it
        script_tags += f'<link rel="preload" href="/static/words-{language}.json" as="fetch" crossorigin>'
    page = f"""<!DOCTYPE html>
<html lang="{language}" data-theme="{view.theme}" data-text="{view.text}" data-layout="{view.layout}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="{THEME_COLORS[view.theme]}">
<title>{html.escape(title)} · ClearPath</title>
<link rel="icon" href="/static/mark.svg" type="image/svg+xml">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/static/touch-icon.png">
<link rel="stylesheet" href="/static/app.css?v={_VERSION}">
{script_tags}
</head>
<body{f' class="{classes}"' if classes else ""}{resident}>
<a class="skip" href="#main">{t("Skip to the page")}</a>
<header class="top">
<a href="/" class="brand"><img src="/static/logo.svg" alt="ClearPath" width="164" height="44"></a>
{_nav(nav, active) if nav else way_back}
</header>
<main id="main">
{banner}{back}
{f'<noscript><p class="note">{t("This page needs JavaScript. Please turn it on and reload.")}</p></noscript>' if scripts else ""}
{before}
{body}
{after}
</main>
<footer>{t(NOT_MEDICAL)}
<br><a href="/display">{t("Text size and display")}</a>
<br><a href="/privacy">{t("Privacy")}</a> · <a href="/terms">{t("Terms")}</a> · <a href="/support">{t("Help")}</a>{_languages()}</footer>
</body>
</html>"""
    return HTMLResponse(page, status_code=status, headers=PAGE_HEADERS)


def _sample_banner() -> str:
    """On every page of a sample home, so nobody takes it for their own."""
    return f"""<form class="note sample" method="post" action="/sample/leave"><span><strong>{t("Sample home")}</strong><br>
{t("Everything here is made up, so try any button. Your own home isn't touched.")}</span>
<button class="secondary">{t("Leave the sample")}</button></form>
"""


def signed_out() -> HTMLResponse:
    return render(t("Sign in"), load("signed-out.html"), status=401)


def page_exists(request: Request, path: str) -> bool:
    scope = {**request.scope, "method": "GET", "path": path, "raw_path": path.encode()}
    return any(route.matches(scope)[0] is Match.FULL for route in request.app.routes)


def settings_list(request: Request) -> str:
    rows = "".join(
        f'<li><a class="row" href="{link.href}">{icon(link.icon)}<span><strong>{t(link.label)}</strong>{t(link.text)}</span>'
        f"{icon('next')}</a></li>"
        for link in SETTINGS
        if page_exists(request, link.href)
    )
    return f'<ul class="rows">{rows}</ul>' if rows else ""
