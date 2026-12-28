"""ClearPath HTTP API (FastAPI).

Routes that the Ring Developer Portal points at:
  GET  /                 App Homepage URL (home.py)
  GET  /ring/link        Account Link URL (Ring redirects the resident here with nonce + time)
  POST /ring/link        the resident confirms on our page; we finish the link with Ring
  POST /oauth/token      Token Exchange URL (Ring posts the one-time authorization code)
  POST /webhooks/ring    Webhook URL (signed events)
The other pages are in home.py, setup.py, display.py, walking_routes.py, learning_pages.py, account.py, family_pages.py,
notification_pages.py and device_codes.py, and their shared look in pages.py.
GET on /oauth/token and /webhooks/ring answers the portal's reachability probe.
"""

from __future__ import annotations

import html
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import account, device_codes, display, family_pages, home, learning_pages, notification_pages, setup, walking_routes
from .alert_pages import create_alert_router
from .config import RingCredentials
from .crypto import is_fresh_link_time, mask_email, nonce_matches, verify_webhook_signature
from .emails import EmailSender
from .events import EventQueue
from .images import ImageStore
from .i18n import t
from .pages import NAV, ViewMiddleware, icon, render, static_files
from .push import PushSender
from .ring_client import RingAuth, RingClient, RingError
from .sessions import sign_in
from .store import Store, TokenRecord

log = logging.getLogger(__name__)


@dataclass
class Deps:
    store: Store
    queue: EventQueue
    ring: RingClient
    creds: RingCredentials
    images: ImageStore | None = None
    emails: EmailSender | None = None  # None when email isn't set up
    base_url: str | None = None  # for links in emails
    push: PushSender | None = None  # None when notifications aren't set up


# ── Pages ───────────────────────────────────────────────────────────────────

def message(heading: str, text: str) -> str:
    return f"""<header class="headline"><span class="badge">{icon("history")}</span>
<div><h1>{heading}</h1><p>{text}</p></div></header>"""


def expired(title: str, status: int) -> HTMLResponse:
    body = message(
        t("This link has expired"),
        t(
            "For your security, connection links only work for a few minutes. "
            "Please open ClearPath in the Ring app and choose Connect again."
        ),
    )
    return render(title, body, status=status)


def create_app(deps: Deps) -> FastAPI:
    app = FastAPI(title="ClearPath", docs_url=None, redoc_url=None, openapi_url=None)
    signing_key = deps.creds.hmac_signing_key
    app.add_middleware(ViewMiddleware)
    app.include_router(home.create_router(deps.store))
    app.include_router(learning_pages.create_router(deps.store))
    app.include_router(setup.create_router(deps.store))
    app.include_router(display.create_router(deps.store))
    app.include_router(walking_routes.create_router(deps.store, deps.images))
    app.include_router(create_alert_router(deps.store, deps.emails, deps.base_url))
    app.include_router(family_pages.create_router(deps.store, deps.images, deps.emails, deps.base_url))
    app.include_router(notification_pages.create_router(deps.store, deps.push, deps.emails))
    app.include_router(device_codes.create_router(deps.store))
    app.include_router(account.create_router(deps.store, deps.images, deps.queue, deps.ring))
    app.mount("/static", static_files)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # ── Token exchange ──────────────────────────────────────────────────────
    @app.get("/oauth/token")
    def token_probe() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/oauth/token")
    def token_exchange(code: str | None = Form(default=None)) -> JSONResponse:
        """Exchange the code (single use, valid ~60s), identify the account, store
        the tokens, and only then answer 200. Any failure answers 5xx so Ring
        knows the install did not complete."""
        if not code:
            return JSONResponse({"error": "missing code"}, status_code=400)
        try:
            tokens = deps.ring.exchange_code(code)
            user = deps.ring.get_user_with_token(tokens.access_token)
            account_id = (user.get("data") or {}).get("id")
            if not account_id:
                raise RingError("users/me", 502, "no account id")
            email = ((user.get("data") or {}).get("attributes") or {}).get("email")
            deps.store.put_pending(
                TokenRecord(
                    account_id=account_id,
                    access_token=tokens.access_token,
                    refresh_token=tokens.refresh_token,
                    expires_at=tokens.expires_at,
                    updated_at=int(time.time()),
                    # Only the masked form is kept; the full email is never stored.
                    account_identifier=mask_email(email),
                )
            )
        except Exception:
            log.exception("token exchange failed")
            return JSONResponse({"error": "token exchange failed"}, status_code=502)
        return JSONResponse({"status": "ok"})

    # ── Account linking ─────────────────────────────────────────────────────
    @app.get("/ring/link", response_class=HTMLResponse)
    def link_page(nonce: str | None = None, time: str | None = None) -> HTMLResponse:
        if not nonce or not time:
            body = message(t("Something is missing"), t("Please start again from the Ring app."))
            return render(t("Link incomplete"), body, status=400)
        if not is_fresh_link_time(time):
            return expired(t("Link expired"), 400)
        # Affirmative opt-in: nothing is linked until the resident presses Connect.
        body = f"""
<h1>{t("Connect ClearPath to your Ring camera")}</h1>
<section class="card">
 <h2>{t("If you connect, ClearPath will")}</h2>
 <ul class="ticks">
  <li>{icon("check")}<span>{t("look at still images your Ring camera has already captured, only in the walking routes you mark")}</span></li>
  <li>{icon("check")}<span>{t("tell the people you choose when something may be blocking a route")}</span></li>
 </ul>
 <p>{t(
     "ClearPath does not recognise faces, identify people or sell your data. You can disconnect "
     "at any time in the Ring app, or delete your account in ClearPath. Either way, your data is deleted."
 )}</p>
 <form method="post" action="/ring/link">
  <input type="hidden" name="nonce" value="{html.escape(nonce)}">
  <input type="hidden" name="time" value="{html.escape(time)}">
  <div class="actions"><button type="submit">{t("Connect ClearPath")}</button></div>
 </form>
</section>
"""
        return render(t("Connect"), body)

    @app.post("/ring/link", response_class=HTMLResponse)
    def link_confirm(nonce: str = Form(default=""), time: str = Form(default="")) -> HTMLResponse:
        if not nonce or not time or not is_fresh_link_time(time):
            return expired(t("Link expired"), 400)
        matched = next(
            (r for r in deps.store.list_pending() if nonce_matches(nonce, time, r.account_id, signing_key)),
            None,
        )
        if matched is None:
            # Expired (pending tokens live 15 minutes), already completed, or never arrived.
            return expired(t("Link not found"), 404)
        try:
            auth = RingAuth.for_account(matched.access_token, matched.account_id)
            deps.ring.complete_app_integration(auth, matched.account_identifier, nonce)
            if deps.store.promote_pending(matched.account_id) is None:
                raise RuntimeError("pending link disappeared before it could be saved")
        except Exception:
            log.exception("account linking failed", extra={"account_id": matched.account_id})
            body = message(t("We couldn't finish connecting"), t("Please try again from the Ring app in a few minutes."))
            return render(t("Could not connect"), body, status=502)
        log.info("account linked", extra={"account_id": matched.account_id})
        body = f"""
<header class="headline clear"><span class="badge">{icon("check")}</span>
<div><h1>{t("ClearPath is connected")}</h1>
<p>{t("Connected as {account}.", account=html.escape(matched.account_identifier))}</p></div></header>
<section class="card"><p>{t("Next, three short steps set up your walking route and alerts.")}</p>
<div class="actions"><a class="button" href="/setup">{t("Start setup")}</a></div></section>
<p class="hint">{t(
    "You're signed in to ClearPath in this browser. If other people use this device, "
    "you can sign out in Settings when you're done."
)}</p>
"""
        response = render(t("Connected"), body, nav=NAV)
        # The nonce proved which Ring account this is, so no password is needed.
        sign_in(deps.store, response, matched.account_id)
        return response

    # ── Webhooks ────────────────────────────────────────────────────────────
    @app.get("/webhooks/ring")
    def webhook_probe() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/ring")
    async def webhook(request: Request) -> JSONResponse:
        raw = await request.body()  # exact bytes: the signature covers these
        if not verify_webhook_signature(raw, request.headers.get("X-Signature"), signing_key):
            log.warning("webhook signature verification failed")
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        try:
            payload: dict[str, Any] = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": "invalid payload"}, status_code=400)

        request_id = (payload.get("meta") or {}).get("request_id")
        try:
            if request_id and not await run_in_threadpool(deps.store.mark_webhook_seen, request_id):
                return JSONResponse({"status": "duplicate"})
            await run_in_threadpool(deps.queue.send, payload)
        except Exception:
            # Transient: forget the request id so Ring's retry is processed, and answer 5xx.
            log.exception("webhook enqueue failed")
            if request_id:
                try:
                    await run_in_threadpool(deps.store.unmark_webhook_seen, request_id)
                except Exception:
                    log.exception("could not clear webhook marker")
            return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
        return JSONResponse({"status": "accepted"})

    return app
