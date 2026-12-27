"""The look every ClearPath page shares: head, navigation, footer and security headers.

A page is a fragment of HTML in templates/ (only what goes inside <main>), shown with

    render("History", load("history.html"), active="history", nav=NAV, scripts=["history.js"])

Styles are in static/app.css, icons in static/icons.svg (`icon("bell")` here, `icon` in app.js).

The Settings page lists each page in SETTINGS that the app really has, so a new page (alerts,
family, account) shows up there as soon as its address exists. Render it with active="settings".
"""

from __future__ import annotations

import hashlib
import html
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Match

STATIC_DIR = Path(__file__).parent / "static"
TEMPLATE_DIR = Path(__file__).parent / "templates"

# Changes with every release, so browsers never mix an old script with a new page.
_VERSION = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(STATIC_DIR.iterdir()) if p.is_file())).hexdigest()[:12]

PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
PAGE_HEADERS = {
    **PRIVATE,
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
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
    Link("home", "/", "Home", "home"),
    Link("route", "/routes", "Route", "route"),
    Link("history", "/history", "History", "history"),
    Link("settings", "/settings", "Settings", "settings"),
]

# The Settings page, in order. A page that doesn't exist yet isn't shown.
SETTINGS = [
    Link("alerts", "/alerts", "Email alerts", "bell", "Who gets an email, and when"),
    Link("notifications", "/notifications", "Phone and reminders", "history", "Notifications, bedtime check, weekly summary, family turns"),
    Link("family", "/family", "Family", "family", "People who can help keep the route clear"),
    Link("delete", "/account/delete", "Delete account", "account", "Remove ClearPath and everything it has saved"),
]


def icon(name: str) -> str:
    return f'<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#{name}"/></svg>'


def load(name: str) -> str:
    return (TEMPLATE_DIR / name).read_text(encoding="utf-8")


def _nav(links: Sequence[Link], active: str | None) -> str:
    items = "".join(
        f'<a href="{link.href}"{" aria-current=page" if link.name == active else ""}>{icon(link.icon)}{link.label}</a>'
        for link in links
    )
    return f'<nav class="tabs" aria-label="Main">{items}</nav>'


def render(
    title: str,
    body: str,
    *,
    active: str | None = None,
    nav: Sequence[Link] = (),
    scripts: Sequence[str] = (),
    status: int = 200,
) -> HTMLResponse:
    """`body` is trusted HTML: escape anything that came from a person or from Ring.
    Pass nav=NAV on the resident's pages. Without it there is only the ClearPath name at the top."""
    script_tags = "".join(f'<script type="module" src="/static/{name}?v={_VERSION}"></script>' for name in ("effects.js", *scripts))
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#141517">
<title>{html.escape(title)} · ClearPath</title>
<link rel="icon" href="/static/mark.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/static/touch-icon.png">
<link rel="stylesheet" href="/static/app.css?v={_VERSION}">
{script_tags}
</head>
<body{' class="has-tabs"' if nav else ""}>
<a class="skip" href="#main">Skip to the page</a>
<header class="top">
<a href="/" class="brand"><img src="/static/logo.svg" alt="ClearPath" width="164" height="44"></a>
{_nav(nav, active) if nav else ""}
</header>
<main id="main">
{'<noscript><p class="note">This page needs JavaScript. Please turn it on and reload.</p></noscript>' if scripts else ""}
{body}
</main>
<footer>ClearPath is not a medical device and does not prevent falls. It points out possible obstructions so they can be checked.</footer>
</body>
</html>"""
    return HTMLResponse(page, status_code=status, headers=PAGE_HEADERS)


def signed_out() -> HTMLResponse:
    return render("Sign in", load("signed-out.html"), status=401)


def _exists(request: Request, path: str) -> bool:
    scope = {**request.scope, "method": "GET", "path": path, "raw_path": path.encode()}
    return any(route.matches(scope)[0] is Match.FULL for route in request.app.routes)


def settings_list(request: Request) -> str:
    rows = "".join(
        f'<li><a class="row" href="{link.href}">{icon(link.icon)}<span><strong>{link.label}</strong>{link.text}</span>'
        f"{icon('next')}</a></li>"
        for link in SETTINGS
        if _exists(request, link.href)
    )
    return f'<ul class="rows">{rows}</ul>' if rows else ""
