"""ClearPath HTTP API (FastAPI).

Routes that the Ring Developer Portal points at:
  GET  /                 App Homepage URL (home.py)
  GET  /ring/link        Account Link URL (Ring redirects the resident here with nonce + time)
  POST /ring/link        the resident confirms on our page; we finish the link with Ring
  POST /oauth/token      Token Exchange URL (Ring posts the one-time authorization code)
  POST /webhooks/ring    Webhook URL (signed events)
  GET  /healthz          the API runs
  GET  /readyz           the API can also reach what it needs
The other pages are in home.py, setup.py, display.py, walking_routes.py, learning_pages.py, account.py, family_pages.py,
notification_pages.py, device_codes.py and legal.py, and their shared look in pages.py.
GET on /oauth/token and /webhooks/ring answers the portal's reachability probe.
"""

from __future__ import annotations

import html
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import account, device_codes, display, family_pages, forms, home, learning_pages, legal, notification_pages, setup
from . import ai_pages, limits, metrics, sample, walking_routes
from .alert_pages import create_alert_router
from .config import RingCredentials
from .crypto import is_fresh_link_time, mask_email, nonce_matches, verify_webhook_signature
from .deletion import forget_account
from .emails import EmailSender
from .envelope import MAX_WEBHOOK_BYTES, BadEvent, check_event
from .events import EventQueue
from .images import ImageStore
from .i18n import later, t
from .legal import Legal
from .limits import BodyLimit, Limiter, TooMany
from .pages import NAV, ViewMiddleware, icon, load, render, static_files
from .push import PushSender
from .ring_client import RingAuth, RingClient, RingError
from .sample import SampleImages
from .sessions import current_session, sign_in
from .store import Store, TokenRecord

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 64_000  # our own forms and pages send far less
NO_CAMERAS = later(
    "Ring didn't list a camera that ClearPath may use. "
    "To add one, open the Ring Appstore in the Ring app, then My Apps and ClearPath, and add the camera there."
)
READY_SECONDS = 15  # how long an answer from /readyz is used again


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
    legal: Legal = field(default_factory=Legal)
    ai: bool = False  # whether there is a model to ask for a second opinion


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
    limiter = Limiter(deps.store, signing_key)
    app.add_middleware(BodyLimit, usual=MAX_BODY_BYTES, special={"/webhooks/ring": MAX_WEBHOOK_BYTES})
    app.add_middleware(ViewMiddleware)
    images = SampleImages(deps.images, deps.store) if deps.images else None
    app.include_router(home.create_router(deps.store))
    app.include_router(sample.create_router(deps.store, limiter))
    app.include_router(learning_pages.create_router(deps.store))
    if deps.ai:  # without it, Settings doesn't list the page either
        app.include_router(ai_pages.create_router(deps.store))
    app.include_router(setup.create_router(deps.store))
    app.include_router(display.create_router(deps.store))
    app.include_router(walking_routes.create_router(deps.store, images, deps.ring, limiter))
    app.include_router(create_alert_router(deps.store, deps.emails, deps.base_url, limiter))
    app.include_router(family_pages.create_router(deps.store, images, deps.emails, deps.base_url, limiter))
    app.include_router(notification_pages.create_router(deps.store, deps.push, deps.emails))
    app.include_router(device_codes.create_router(deps.store, limiter))
    app.include_router(account.create_router(deps.store, deps.images, deps.queue, deps.ring))
    app.include_router(legal.create_router(deps.legal))
    app.mount("/static", static_files)

    @app.exception_handler(TooMany)
    def too_many(request: Request, exc: TooMany) -> Response:
        log.warning("too many requests", extra={"path": request.url.path})
        text = t("That was tried many times. Please wait a few minutes and try again.")
        if request.url.path.startswith(("/api/", "/oauth/")):
            answer: Response = JSONResponse({"detail": text}, status_code=429)
        else:
            answer = render(t("Please wait"), message(t("Please wait a little"), text), status=429)
        answer.headers["Retry-After"] = str(exc.retry_after)
        return answer

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    last_look = {"at": 0.0, "ready": False}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        # Anyone can ask, so it doesn't say what is wrong. The log does.
        if time.monotonic() - last_look["at"] > READY_SECONDS or not last_look["at"]:
            broken = []
            for name, look in (("table", deps.store.ping), ("pictures", deps.images.ping if deps.images else None)):
                try:
                    if look is None:
                        raise RuntimeError("not set up")
                    look()
                except Exception:
                    log.exception("not ready", extra={"part": name})
                    broken.append(name)
            last_look.update(at=time.monotonic(), ready=not broken)
        ready = last_look["ready"]
        return JSONResponse({"status": "ok" if ready else "not ready"}, status_code=200 if ready else 503)

    # ── Token exchange ──────────────────────────────────────────────────────
    @app.get("/oauth/token")
    def token_probe() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/oauth/token")
    def token_exchange(code: str | None = Form(default=None, max_length=4000)) -> JSONResponse:
        """Exchange the code (single use, valid ~60s), identify the account, store
        the tokens, and only then answer 200. Any failure answers 5xx so Ring
        knows the install did not complete."""
        if not code:
            return JSONResponse({"error": "missing code"}, status_code=400)
        limiter.check(limits.TOKEN_EXCHANGE, "everyone")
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
    def link_page(request: Request, nonce: str | None = None, time: str | None = None) -> HTMLResponse:
        if not nonce or not time:
            body = message(t("Something is missing"), t("Please start again from the Ring app."))
            return render(t("Link incomplete"), body, status=400)
        if not is_fresh_link_time(time):
            return expired(t("Link expired"), 400)
        return already_connected(request, nonce, time) or ask_to_connect(request, nonce, time)

    def already_connected(request: Request, nonce: str, time: str) -> HTMLResponse | None:
        """For someone who opens the link again after it worked, in the browser it signed in."""
        session = current_session(deps.store, request)
        if session is None or not nonce_matches(nonce, time, session.account.account_id, signing_key):
            return None
        if any(r.account_id == session.account.account_id for r in deps.store.list_pending()):
            return None  # connecting again, with new tokens
        body = f"""
<header class="headline clear"><span class="badge">{icon("check")}</span>
<div><h1>{t("Already connected")}</h1>
<p>{t("Connected as {account}.", account=html.escape(session.account.account_identifier))}</p></div></header>
<div class="actions"><a class="button" href="/">{t("Go to the home page")}</a></div>
"""
        return render(t("Already connected"), body, nav=NAV)

    def ask_to_connect(request: Request, nonce: str, time: str, problem: str = "") -> HTMLResponse:
        # Affirmative opt-in: nothing is linked until the resident presses Connect.
        token = forms.form_token(request)
        note = f'<p class="note bad" role="alert">{problem}</p>' if problem else ""
        body = f"""
{note}<h1>{t("Connect ClearPath to your Ring camera")}</h1>
<section class="card">
 <h2>{t("If you connect, ClearPath will")}</h2>
 <ul class="ticks">
  <li>{icon("check")}<span>{t("get still pictures your Ring cameras have already taken, only from the cameras you choose, and look for changes on the walking routes you mark")}</span></li>
  <li>{icon("check")}<span>{t("save each of those pictures whole, with everything the camera sees, for 7 days")}</span></li>
  <li>{icon("check")}<span>{t("tell the people you choose when something may be blocking a route")}</span></li>
 </ul>
 <p>{t(
     "ClearPath does not recognise faces, identify people or sell your data. You can disconnect "
     "at any time in the Ring app, or delete your account in ClearPath. Either way, your data is deleted."
 )}</p>
 <p>{t('Please read the <a href="/privacy">privacy policy</a> and the <a href="/terms">terms</a> first. By connecting, you agree to them.')}</p>
 <form method="post" action="/ring/link">{forms.hidden(token)}
  <input type="hidden" name="nonce" value="{html.escape(nonce)}">
  <input type="hidden" name="time" value="{html.escape(time)}">
  <div class="actions"><button type="submit">{t("Connect ClearPath")}</button></div>
 </form>
</section>
"""
        return forms.keep(render(t("Connect"), body, status=403 if problem else 200), token)

    @app.post("/ring/link", response_class=HTMLResponse)
    def link_confirm(
        request: Request,
        nonce: str = Form(default="", max_length=200),
        time: str = Form(default="", max_length=20),
        form_token: str = Form(default="", max_length=200),
    ) -> HTMLResponse:
        if not nonce or not time or not is_fresh_link_time(time):
            return expired(t("Link expired"), 400)
        if not forms.is_ours(request, form_token):
            return ask_to_connect(request, nonce, time, t("Please press Connect here, on this page."))
        limiter.check_address(limits.LINK, request)
        matched = next(
            (r for r in deps.store.list_pending() if nonce_matches(nonce, time, r.account_id, signing_key)),
            None,
        )
        if matched is None:
            # Expired (pending tokens live 15 minutes), already completed, or never arrived.
            return already_connected(request, nonce, time) or expired(t("Link not found"), 404)
        try:
            if not matched.completed:  # if only our side failed last time, Ring has it already
                auth = RingAuth.for_account(matched.access_token, matched.account_id)
                deps.ring.complete_app_integration(auth, matched.account_identifier, nonce)
                deps.store.note_completed(matched.account_id, deps.legal.version)
            if deps.store.get_linked(matched.account_id) is None:
                # Nothing from an earlier connection may show up in this one.
                forget_account(deps.store, deps.images, matched.account_id)
            try:
                linked = deps.store.promote_pending(matched.account_id)
            except Exception:
                log.warning("linking not saved; trying once more", exc_info=True)
                linked = deps.store.promote_pending(matched.account_id) or deps.store.get_linked(matched.account_id)
            if linked is None:
                raise RuntimeError("pending link disappeared before it could be saved")
        except Exception:
            log.exception("account linking failed", extra={"account_id": matched.account_id})
            body = message(t("We couldn't finish connecting"), t("Please try again from the Ring app in a few minutes."))
            return render(t("Could not connect"), body, status=502)
        log.info("account linked", extra={"account_id": matched.account_id})
        home_link = '<a class="button{}" href="/">' + t("Go to the home page") + "</a>"
        if deps.store.list_routes(matched.account_id):  # connected again
            next_steps = f"""<p>{t("Your routes are still here, and ClearPath keeps checking them.")}</p>
<div class="actions">{home_link.format("")}</div>"""
        else:
            next_steps = f"""<section class="card"><h2>{t("What happens next")}</h2>
<p>{t("Nothing is saved yet. Three short steps set up your walking route and alerts. After that, ClearPath checks the route each time your camera sees movement, and tells you when something seems to stay in the way.")}</p>
<div class="actions"><a class="button" href="/setup">{t("Start setup")}</a>{home_link.format(" secondary")}</div></section>
{load("sample-offer.html")}"""
        body = f"""
<header class="headline clear"><span class="badge">{icon("check")}</span>
<div><h1>{t("ClearPath is connected")}</h1>
<p>{t("Connected as {account}.", account=html.escape(matched.account_identifier))}</p></div></header>
<h2>{t("Your cameras")}</h2>
<ul class="rows" id="devices"></ul>
<p class="hint" id="finding">{t("Asking Ring for your cameras…")}</p>
<p class="note" id="none" hidden>{t(NO_CAMERAS)}</p>
{next_steps}
<p id="message" role="alert" hidden></p>
<p class="hint">{t(
    "You're signed in to ClearPath in this browser. If other people use this device, "
    "you can sign out in Settings when you're done."
)}</p>
"""
        # The page asks for the cameras itself. Waiting for Ring here could lose this answer.
        response = render(t("Connected"), body, nav=NAV, scripts=["connected.js"])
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
        try:
            check_event(payload)
        except BadEvent as exc:
            metrics.count("EventsRefused")
            log.error("webhook refused: it isn't as expected", extra={"reason": str(exc)})
            return JSONResponse({"error": "invalid payload"}, status_code=400)

        request_id = str(payload["meta"].get("request_id") or "")

        def accept() -> bool:
            # Marked only once it's on the queue. If this is cut off in between, Ring sends it again and
            # it's on the queue twice, which the worker doesn't mind. The other way round, it would be lost.
            if request_id and deps.store.was_webhook_seen(request_id):
                return False
            deps.queue.send(payload)
            if request_id:
                try:
                    deps.store.mark_webhook_seen(request_id)
                except Exception:
                    log.warning("webhook not marked as seen", exc_info=True)
            return True

        try:
            if not await run_in_threadpool(accept):
                return JSONResponse({"status": "duplicate"})
        except Exception:
            log.exception("webhook enqueue failed")
            return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
        return JSONResponse({"status": "accepted"})

    return app
