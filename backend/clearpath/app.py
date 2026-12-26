"""ClearPath HTTP API (FastAPI).

Routes that the Ring Developer Portal points at:
  GET  /                 App Homepage URL
  GET  /ring/link        Account Link URL (Ring redirects the resident here with nonce + time)
  POST /ring/link        the resident confirms on our page; we finish the link with Ring
  POST /oauth/token      Token Exchange URL (Ring posts the one-time authorization code)
  POST /webhooks/ring    Webhook URL (signed events)
The page for choosing a picture and drawing the walking route is in walking_routes.py.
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

from .alert_pages import create_alert_router
from .config import RingCredentials
from .crypto import is_fresh_link_time, mask_email, nonce_matches, verify_webhook_signature
from .emails import EmailSender
from .events import EventQueue
from .images import ImageStore
from .ring_client import RingAuth, RingClient, RingError
from .sessions import sign_in
from .store import Store, TokenRecord
from .walking_routes import create_router, static_files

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


# ── Pages ───────────────────────────────────────────────────────────────────

_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · ClearPath</title>
<style>
 body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;max-width:36rem;margin:3rem auto;padding:0 1.25rem;
 line-height:1.6;color:#1b1f24;font-size:1.125rem}}
 h1{{font-size:1.75rem;line-height:1.25}} .muted{{color:#57606a;font-size:1rem}}
 button,.button{{display:inline-block;text-decoration:none;font-size:1.125rem;padding:.75rem 1.5rem;border-radius:.5rem;border:0;background:#1f6feb;color:#fff;cursor:pointer}}
 button:focus-visible,.button:focus-visible{{outline:3px solid #0b3d91;outline-offset:2px}}
</style></head><body><main>{body}</main></body></html>"""


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), body=body), status_code=status)


HOME_BODY = """
<h1>ClearPath</h1>
<p>ClearPath uses the Ring camera you already have to spot things that may be left
blocking a walking route at home, such as a box or a laundry basket, and lets the
people you choose help clear them.</p>
<p>ClearPath watches the room, not the person. It does not recognise faces or identify anyone.</p>
<p class="muted">ClearPath is not a medical device and does not prevent falls. It points out
possible obstructions so they can be checked.</p>
<p><a href="/routes">Set up your walking route</a></p>
<p class="muted">To connect or disconnect ClearPath, use the Ring app.</p>
"""

EXPIRED_BODY = """
<h1>This link has expired</h1>
<p>For your security, connection links only work for a few minutes.
Please open ClearPath in the Ring app and choose Connect again.</p>
"""


def create_app(deps: Deps) -> FastAPI:
    app = FastAPI(title="ClearPath", docs_url=None, redoc_url=None, openapi_url=None)
    signing_key = deps.creds.hmac_signing_key
    app.include_router(create_router(deps.store, deps.images))
    app.include_router(create_alert_router(deps.store, deps.emails, deps.base_url))
    app.mount("/static", static_files)

    @app.get("/", response_class=HTMLResponse)
    def homepage() -> HTMLResponse:
        return page("Home", HOME_BODY)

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
            return page("Link incomplete", "<h1>Something is missing</h1><p>Please start again from the Ring app.</p>", 400)
        if not is_fresh_link_time(time):
            return page("Link expired", EXPIRED_BODY, 400)
        # Affirmative opt-in: nothing is linked until the resident presses Connect.
        body = f"""
<h1>Connect ClearPath to your Ring camera</h1>
<p>If you connect, ClearPath will:</p>
<ul>
 <li>look at still images your Ring camera has already captured, only in the walking routes you mark;</li>
 <li>tell the people you choose when something may be blocking a route.</li>
</ul>
<p>ClearPath does not recognise faces, identify people or sell your data. You can disconnect
at any time in the Ring app, and ClearPath then deletes your data.</p>
<form method="post" action="/ring/link">
 <input type="hidden" name="nonce" value="{html.escape(nonce)}">
 <input type="hidden" name="time" value="{html.escape(time)}">
 <button type="submit">Connect ClearPath</button>
</form>
<p class="muted">ClearPath is not a medical device and does not prevent falls.</p>
"""
        return page("Connect", body)

    @app.post("/ring/link", response_class=HTMLResponse)
    def link_confirm(nonce: str = Form(default=""), time: str = Form(default="")) -> HTMLResponse:
        if not nonce or not time or not is_fresh_link_time(time):
            return page("Link expired", EXPIRED_BODY, 400)
        matched = next(
            (r for r in deps.store.list_pending() if nonce_matches(nonce, time, r.account_id, signing_key)),
            None,
        )
        if matched is None:
            # Expired (pending tokens live 15 minutes), already completed, or never arrived.
            return page("Link not found", EXPIRED_BODY, 404)
        try:
            auth = RingAuth.for_account(matched.access_token, matched.account_id)
            deps.ring.complete_app_integration(auth, matched.account_identifier, nonce)
            if deps.store.promote_pending(matched.account_id) is None:
                raise RuntimeError("pending link disappeared before it could be saved")
        except Exception:
            log.exception("account linking failed", extra={"account_id": matched.account_id})
            return page(
                "Could not connect",
                "<h1>We couldn't finish connecting</h1><p>Please try again from the Ring app in a few minutes.</p>",
                502,
            )
        log.info("account linked", extra={"account_id": matched.account_id})
        response = page(
            "Connected",
            f"""
<h1>ClearPath is connected</h1>
<p>Connected as {html.escape(matched.account_identifier)}.</p>
<p>Next, choose a clear picture from your camera and draw the walking route on it.</p>
<p><a class="button" href="/routes">Set up your walking route</a></p>
<p class="muted">You're signed in to ClearPath in this browser. If other people use this device,
sign out when you're done.</p>
""",
        )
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
