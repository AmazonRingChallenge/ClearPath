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

from . import family, forms
from .deletion import forget_if_gone
from .i18n import same_language_here, t
from .limits import SIGN_IN, Limiter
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


def create_router(store: Store, limiter: Limiter) -> APIRouter:
    router = APIRouter()

    def new_code(people: list[tuple[str, str]]) -> str:
        code = "".join(secrets.choice(LETTERS) for _ in range(LENGTH))
        store.put_sign_in_code(_hash(code), people, CODE_SECONDS)
        for account_id, _ in people:
            forget_if_gone(store, None, account_id)
        return f"{code[:4]}-{code[4:]}"

    def body(request: Request, action: str, code: str = "") -> str:
        if not code:
            return (
                f"<h1>{t('Use ClearPath on another device')}</h1>"
                '<section class="card"><p>'
                + t(
                    "Get a code here, then type it in ClearPath on your other phone, tablet or computer. "
                    "You'll need this if ClearPath on your Home Screen asks you to sign in."
                )
                + f'</p><form method="post" action="{action}"><div class="actions"><button>{t("Show me a code")}</button></div></form></section>'
            )
        address = html.escape(f"{request.url.hostname}/code")
        return (
            f'<h1>{t("Your code")}</h1><section class="card"><p class="code">{code}</p><p>'
            + t(
                "On the other device, open ClearPath and choose <strong>Type a code</strong>. "
                "You can also go to {address}. The code works once, for 10 minutes.",
                address=address,
            )
            + f'</p><p class="note attention">{t("Whoever has this code can see what you see. Don't send it to anyone.")}</p>'
            f'<form method="post" action="{action}"><div class="actions"><button class="secondary">{t("Make a new code")}</button></div></form></section>'
        )

    @router.get("/device-code", response_class=HTMLResponse)
    @router.post("/device-code", response_class=HTMLResponse)
    def resident_code(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        code = new_code([(session.account.account_id, RESIDENT_ID)]) if request.method == "POST" else ""
        return render(t("Another device"), body(request, "/device-code", code), active="settings", nav=NAV)

    @router.get("/shared/device-code", response_class=HTMLResponse)
    @router.post("/shared/device-code", response_class=HTMLResponse)
    def family_code(request: Request) -> HTMLResponse:
        homes = family.current_homes(store, request)
        if not homes:
            return render(t("Signed out"), load("family-signed-out.html"), status=401)
        # One code for all the homes they help in.
        people = [(h.member.account_id, h.member.member_id) for h in homes]
        code = new_code(people) if request.method == "POST" else ""
        return render(t("Another device"), body(request, "/shared/device-code", code))

    def ask(request: Request, problem: str = "", status: int = 200) -> HTMLResponse:
        token = forms.form_token(request)
        note = f'<p class="note bad" role="alert">{problem}</p>' if problem else ""
        body = note + load("code.html").replace("{form_token}", forms.hidden(token))
        return forms.keep(render(t("Sign in with a code"), body, status=status), token)

    @router.get("/code", response_class=HTMLResponse)
    def code_page(request: Request) -> HTMLResponse:
        return ask(request)

    @router.post("/code")
    def use_code(
        request: Request, code: str = Form(default="", max_length=100), form_token: str = Form(default="", max_length=200)
    ) -> Response:
        # Otherwise another website could sign someone in to an account that isn't theirs.
        if not forms.is_ours(request, form_token):
            return ask(request, t("Please type the code here."), 403)
        limiter.check_address(SIGN_IN, request)
        found = [(a, p) for a, p in store.use_sign_in_code(_hash(tidy(code))) if store.get_linked(a)]
        if found and found[0][1] == RESIDENT_ID:
            response = RedirectResponse("/", status_code=303)
            sign_in(store, response, found[0][0])
        elif members := [m for a, p in found if (m := store.get_member(a, p))]:
            response = RedirectResponse("/shared", status_code=303)
            try:
                family.sign_in(store, request, response, members)
            except family.HomesFull:
                return ask(request, t("This browser can't show any more homes. Leave one first."), 409)
        else:
            return ask(request, t("That code isn't right, or it's more than 10 minutes old. Please get a new one."), 422)
        same_language_here(store, request, response, *found[0])
        log.info("signed in with a device code", extra={"accounts": [a for a, _ in found]})
        return response

    return router
