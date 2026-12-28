"""ClearPath in other languages.

    t("Hello {name}", name="Rosa")     the text in the language of whoever it is for

The English text is the key, and static/words-<language>.json has the translations. A text that is
missing there shows in English. Templates mark their text with [[double brackets]], scripts use
t() from app.js, and later() marks a text here that is translated where it's shown.

To add a language: add it to LANGUAGES, run `python scripts/words.py fr` to get a file with every
text, and fill it in. tests/test_languages.py says what is missing. This works for languages that,
like English, need at most one form for one thing and one for several, and are read left to right.

On a page the language is the one picked on this device, or else what the browser asks for
(pages.ViewMiddleware). Emails and notifications have no browser to ask, so the language each
person uses is kept in their NotifySettings, and `speaking` switches to it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from fastapi import Request, Response

from .store import RESIDENT_ID, NotifySettings, Store

LANGUAGES = {"en": "English", "es": "Español"}  # each in its own words
DEFAULT = "en"
COOKIE = "clearpath-language"
YEAR = 365 * 24 * 60 * 60

_language: ContextVar[str] = ContextVar("language", default=DEFAULT)


def current_language() -> str:
    return _language.get()


def set_language(language: str) -> None:
    _language.set(language if language in LANGUAGES else DEFAULT)


@contextmanager
def speaking(language: str) -> Iterator[None]:
    """For messages to one person, made while nobody or someone else is looking at a page."""
    before = _language.set(language if language in LANGUAGES else DEFAULT)
    try:
        yield
    finally:
        _language.reset(before)


# ── Words ──────────────────────────────────────────────────────────────────


@lru_cache(maxsize=None)
def _file(language: str) -> dict[str, dict[str, str]]:
    if language == DEFAULT:
        return {"words": {}, "fixes": {}}
    path = Path(__file__).parent / "static" / f"words-{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def t(text: str, **values: object) -> str:
    """The same as t() in app.js. The result is plain text if `text` is: escape it as usual."""
    file = _file(current_language())
    found = file["words"].get(text) or text
    if values:
        found = re.sub(r"\{(\w+)\}", lambda m: str(values.get(m[1], m[0])), found)
        # Small words that depend on what was filled in, such as "a las 1:05", which should be "a la 1:05".
        for wrong, right in file["fixes"].items():
            found = found.replace(wrong, right)
    return found


def later(text: str) -> str:
    """Marks a text for translation (scripts/words.py finds it) without translating it yet."""
    return text


# ── Which language ─────────────────────────────────────────────────────────


def pick_language(cookie: str, accept: str) -> str:
    """What was picked on this device, or the first language the browser asks for that we have."""
    if cookie in LANGUAGES:
        return cookie
    wanted = []
    for part in accept.split(","):
        name, _, quality = part.strip().partition(";q=")
        try:
            wanted.append((-float(quality or 1), name.split("-")[0].lower()))
        except ValueError:
            continue
    return next((name for quality, name in sorted(wanted, key=lambda w: w[0]) if quality and name in LANGUAGES), DEFAULT)


def keep_on_device(response: Response, language: str) -> None:
    response.set_cookie(COOKIE, language, max_age=YEAR, path="/", secure=True, httponly=True, samesite="lax")


def language_of(store: Store, account_id: str, person: str) -> str:
    """The language for messages to this person: a member id or RESIDENT_ID."""
    settings = store.get_notify(account_id, person)
    return settings.language if settings and settings.language in LANGUAGES else DEFAULT


def remember_language(store: Store, account_id: str, person: str, *, picked: bool = False) -> None:
    """Keep the language of this page for messages to this person. Without `picked`, only if we don't know it yet."""
    for _ in range(3):
        settings = store.get_notify(account_id, person) or NotifySettings(account_id, person)
        if settings.language == current_language() or (settings.language and not picked):
            return
        if store.put_notify(replace(settings, language=current_language())):
            break
    # They may have been removed, or the account deleted, while this was saving. Keep nothing.
    if store.get_linked(account_id) is None:
        store.delete_account(account_id)
    elif person != RESIDENT_ID and store.get_member(account_id, person) is None:
        store.remove_member(account_id, person)


def same_language_here(store: Store, request: Request, response: Response, account_id: str, person: str) -> None:
    """After signing in on another device: use the language they use elsewhere, unless one was picked here."""
    settings = store.get_notify(account_id, person)
    if COOKIE not in request.cookies and settings and settings.language in LANGUAGES:
        keep_on_device(response, settings.language)
