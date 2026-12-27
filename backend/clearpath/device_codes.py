"""Signing in on another device with a short code shown on one that is signed in already.

Mostly for iPhones: ClearPath added to the Home Screen doesn't share Safari's sign-in, and only
the added app can get notifications.

  GET, POST /device-code            the resident gets a code
  GET, POST /shared/device-code     someone they invited gets one
  GET, POST /code                   type it on the other device

A code works once, for 10 minutes. It has 8 characters out of 31, far too many to guess in that
time. Only its hash is stored.
"""

from __future__ import annotations

import hashlib
import html
import logging
import secrets

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import family
from .pages import NAV, load, render, signed_out
from .sessions import current_session, sign_in
from .store import RESIDENT_ID, Store

log = logging.getLogger(__name__)

CODE_SECONDS = 10 * 60
LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # none that look alike
LENGTH = 8


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def tidy(typed: str) -> str:
    return "".join(c for c in typed.upper() if c.isalnum())


def create_router(store: Store) -> APIRouter:
    router = APIRouter()

    def new_code(account_id: str, person: str) -> str:
        code = "".join(secrets.choice(LETTERS) for _ in range(LENGTH))
        store.put_sign_in_code(_hash(code), account_id, person, CODE_SECONDS)
        if store.get_linked(account_id) is None:
            store.delete_account(account_id)
        return f"{code[:4]}-{code[4:]}"

    def body(request: Request, action: str, code: str = "") -> str:
        if not code:
            return (
                "<h1>Use ClearPath on another device</h1>"
                '<section class="card"><p>Get a code here, then type it in ClearPath on your other phone, tablet or '
                "computer. You'll need this if ClearPath on your Home Screen asks you to sign in.</p>"
                f'<form method="post" action="{action}"><div class="actions"><button>Show me a code</button></div></form></section>'
            )
        address = html.escape(f"{request.url.hostname}/code")
        return (
            f'<h1>Your code</h1><section class="card"><p class="code">{code}</p>'
            "<p>On the other device, open ClearPath and choose <strong>Type a code</strong>. "
            f"You can also go to {address}. The code works once, for 10 minutes.</p>"
            '<p class="note attention">Whoever has this code can see what you see. Don\'t send it to anyone.</p>'
            f'<form method="post" action="{action}"><div class="actions"><button class="secondary">Make a new code</button></div></form></section>'
        )

    @router.get("/device-code", response_class=HTMLResponse)
    @router.post("/device-code", response_class=HTMLResponse)
    def resident_code(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        code = new_code(session.account.account_id, RESIDENT_ID) if request.method == "POST" else ""
        return render("Another device", body(request, "/device-code", code), active="settings", nav=NAV)

    @router.get("/shared/device-code", response_class=HTMLResponse)
    @router.post("/shared/device-code", response_class=HTMLResponse)
    def family_code(request: Request) -> HTMLResponse:
        session = family.current_family_session(store, request)
        if session is None:
            return render("Signed out", load("family-signed-out.html"), status=401)
        member = session.member
        code = new_code(member.account_id, member.member_id) if request.method == "POST" else ""
        return render("Another device", body(request, "/shared/device-code", code))

    def ask(problem: str = "", status: int = 200) -> HTMLResponse:
        note = f'<p class="note bad" role="alert">{problem}</p>' if problem else ""
        return render("Sign in with a code", note + load("code.html"), status=status)

    @router.get("/code", response_class=HTMLResponse)
    def code_page() -> HTMLResponse:
        return ask()

    @router.post("/code")
    def use_code(request: Request, code: str = Form(default="", max_length=100)) -> Response:
        # Otherwise another website could sign someone in to an account that isn't theirs.
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return ask("Please type the code here.", 403)
        found = store.use_sign_in_code(_hash(tidy(code)))
        wrong = ask("That code isn't right, or it's more than 10 minutes old. Please get a new one.", 422)
        if found is None or store.get_linked(found[0]) is None:
            return wrong
        account_id, person = found
        if person == RESIDENT_ID:
            response = RedirectResponse("/", status_code=303)
            sign_in(store, response, account_id)
        else:
            member = store.get_member(account_id, person)
            if member is None:
                return wrong
            response = RedirectResponse("/shared", status_code=303)
            family.sign_in(store, response, member)
        log.info("signed in with a device code", extra={"account_id": account_id, "person": person})
        return response

    return router
