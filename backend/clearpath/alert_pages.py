"""The pages for email alerts, and signing in with a code sent by email.

  GET  /alerts               the settings page
  POST /alerts/address       send a code to an address
  POST /alerts/code          confirm the address with the code
  POST /alerts/frequency     how often, or off
  POST /alerts/test          send a test email
  POST /alerts/remove        forget the address

From links in emails, without a sign-in (alerts.py says what those links allow):
  GET  /alerts/open          the home page, by way of signing in if needed
  POST /alerts/open          send a sign-in code to the confirmed address, or check one
  GET  /alerts/unsubscribe   ask how often, or off
  POST /alerts/unsubscribe   save it; mail apps call this for their own Unsubscribe button

An address is confirmed by typing the code in a browser that is already signed in, not by
pressing a link in the email. If the resident mistypes the address, whoever gets the email
can't use it for anything. This matters because a confirmed address can sign in.

GET requests never change anything, because mail filters open links before people do. Forms
from other websites arrive without the cookie (SameSite=Lax), so they can't act for anyone.
"""

from __future__ import annotations

import html
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import replace

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from . import forms
from .alerts import DAY_SECONDS, FREQUENCIES, email_link
from .crypto import mask_email
from .deletion import forget_if_gone
from .emails import EmailSender, clean_address, compose
from .i18n import later, same_language_here, t
from .limits import SIGN_IN, Limiter
from .pages import NAV, render, signed_out, translated
from .sample import NO_EMAILS
from .sessions import Session, current_session, sign_in, split_token
from .store import RESIDENT_ID, AlertSettings, Store, is_sample

log = logging.getLogger(__name__)

CODE_SECONDS = 15 * 60
CODE_TRIES = 5
# Codes and test emails for one account. Someone could type a stranger's address.
MAILS_PER_DAY = 8
MAIL_GAP_SECONDS = 20

NEW_CODE_NEEDED = later("That code has expired or was tried too many times. Please ask for a new one.")
TOO_MANY = later("That's a lot of emails in a short time. Please wait a little and try again.")
NOT_SENT = later("The email couldn't be sent. Please check the address, or try again in a few minutes.")
BUSY = later("Something else was being saved at the same time. Please try again.")

DONE = {
    "confirmed": later("Your address is confirmed, and alerts are on."),
    "saved": later("Saved."),
    "tested": later("A test email is on its way. If you don't see it in a few minutes, check your spam folder."),
    "removed": later("Your address is deleted, and alerts are off."),
}


class Problem(Exception):
    """Something to tell the resident, in words for them."""

    def __init__(self, text: str, status: int = 422) -> None:
        super().__init__(text)
        self.text, self.status = text, status


def _hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{html.escape(value)}">'


def _code_field() -> str:
    return (
        f'<label class="field">{t("6-digit code")}<input type="text" name="code" required inputmode="numeric" '
        'autocomplete="one-time-code" pattern="[0-9 ]{6,9}" maxlength="9" '
        f'title="{t("The 6 digits from the email")}"></label>'
    )


def _frequency_fields(settings: AlertSettings) -> str:
    current = settings.every_days if settings.enabled else 0
    options = "".join(
        f'<label class="choice"><input type="radio" name="every_days" value="{days}"{" checked" if days == current else ""}>'
        f"<span>{t(label)}</span></label>"
        for days, label in (*FREQUENCIES.items(), (0, later("Off")))
    )
    return f"<fieldset><legend>{t("How often")}</legend>{options}</fieldset>"


def create_alert_router(store: Store, emails: EmailSender | None, base_url: str | None, limiter: Limiter) -> APIRouter:
    router = APIRouter()

    # ── Showing pages ───────────────────────────────────────────────────────

    def show(title: str, body: str, *, status: int = 200, bad: str = "", good: str = "", nav: bool = False) -> HTMLResponse:
        if bad:
            body = f'<p class="note bad" role="alert">{html.escape(bad)}</p>\n{body}'
        elif good:
            body = f'<p class="note" role="status">{html.escape(good)}</p>\n{body}'
        return render(title, body, active="settings" if nav else None, nav=NAV if nav else (), status=status)

    def settings_page(session: Session, *, status: int = 200, bad: str = "", good: str = "") -> HTMLResponse:
        settings = store.get_alerts(session.account.account_id)
        body = translated(
            "<h1>[[Email alerts]]</h1>"
            "<p>[[ClearPath can email you when it sees a possible obstruction: something new that has stayed in the "
            "same spot on your walking route. The email has a link to the picture, not the picture itself.]]</p>"
            '<p>[[Would you rather hear on your phone? <a href="/notifications">Turn on phone notifications</a>.]]</p>'
        )
        waiting = settings and settings.code and settings.code_for == "address" and settings.code_until > time.time()
        if emails is None:
            body += f'<p class="note attention">{t("Email isn't set up for ClearPath yet, so alerts aren't available.")}</p>'
        elif waiting:
            body += f"""<section class="card">
<form method="post" action="/alerts/code">
 <p>{t("We sent a code to <strong>{address}</strong>. It works for 15 minutes.", address=html.escape(settings.code_email))}</p>
 {_code_field()}
 <div class="actions"><button>{t("Confirm")}</button></div>
</form>
<details><summary>{t("I didn't get it")}</summary>
 <p>{t("Check your spam folder first, or send a new code. You can correct the address here too.")}</p>
 {address_form(settings.code_email, t("Send a new code"))}
</details></section>"""
        elif not settings or not settings.email:
            body += f"""<section class="card">{address_form("", t("Send me a code"))}
<p class="hint">{t("We'll send a code to check that the address is yours. ClearPath uses it only for alerts and for signing you in.")}</p></section>"""
        if settings and settings.email:
            change_address = "" if waiting else f"""
<details><summary>{t("Use a different address")}</summary>{address_form("", t("Send me a code"))}</details>"""
            body += f"""
<section class="card"><form method="post" action="/alerts/frequency">
 <p>{t("Alerts go to <strong>{address}</strong>.", address=html.escape(settings.email))}</p>
 {_frequency_fields(settings)}
 <p class="hint">{t("If more is found before the next email is due, you'll hear about it then, if it's still there.")}</p>
 <div class="actions"><button>{t("Save")}</button></div>
</form></section>
<section class="card"><h2>{t("Your address")}</h2>
<div class="actions">
 <form method="post" action="/alerts/test"><button class="secondary">{t("Send a test email")}</button></form>
 <form method="post" action="/alerts/remove"><button class="secondary">{t("Delete my address")}</button></form>
</div>{change_address}</section>"""
        return show(t("Email alerts"), body, status=status, bad=bad, good=good, nav=True)

    def address_form(value: str, label: str) -> str:
        return f"""<form method="post" action="/alerts/address">
 <label class="field">{t("Email address")}
 <input type="email" name="email" value="{html.escape(value)}" required autocomplete="email" maxlength="254"></label>
 <div class="actions"><button>{label}</button></div></form>"""

    def bad_link() -> HTMLResponse:
        return show(
            t("Link not working"),
            translated(
                '<section class="card"><h1>[[This link doesn\'t work any more]]</h1>'
                "<p>[[It may be from an address you've since removed. "
                'You can still open <a href="/">ClearPath</a> or <a href="/alerts">your alert settings</a>.]]</p></section>'
            ),
            status=404,
        )

    # ── Changing settings ───────────────────────────────────────────────────

    def change(account_id: str, update: Callable[[AlertSettings], AlertSettings], *, create: bool = False) -> AlertSettings:
        """Apply `update` to the saved settings. It may run again if something else saved first."""
        for _ in range(5):
            current = store.get_alerts(account_id)
            if current is None:
                if not create:
                    raise Problem(t("Please start again."), 409)
                current = AlertSettings(account_id, secrets.token_urlsafe(24))
            new = update(current)
            if store.put_alerts(new):
                if forget_if_gone(store, None, account_id):
                    raise Problem(t("Please sign in again."), 401)
                return new
        raise Problem(t(BUSY), 409)

    def count_mail(settings: AlertSettings) -> list[int]:
        now = int(time.time())
        recent = [t for t in settings.mails_at if t > now - DAY_SECONDS]
        if len(recent) >= MAILS_PER_DAY or (recent and now - recent[-1] < MAIL_GAP_SECONDS):
            raise Problem(t(TOO_MANY), 429)
        return [*recent, now]

    def send_code(account_id: str, purpose: str, address: str | None = None) -> None:
        """Email a new code to `address`, or to the confirmed one."""
        if emails is None:
            raise Problem(t("Email isn't set up for ClearPath yet."), 503)
        if is_sample(account_id):
            raise Problem(t(NO_EMAILS), 409)
        code = f"{secrets.randbelow(10**6):06d}"

        def update(settings: AlertSettings) -> AlertSettings:
            to = address or settings.email
            if not to:
                raise Problem(t("There's no confirmed email address for this account."), 409)
            return replace(
                settings,
                code=code,
                code_for=purpose,
                code_email=to,
                code_until=int(time.time()) + CODE_SECONDS,
                code_tries=0,
                mails_at=count_mail(settings),
            )

        settings = change(account_id, update, create=address is not None)
        if purpose == "address":
            what = t("Type it on the ClearPath page to confirm this address. It works for 15 minutes.")
        else:
            what = t("Type it on the ClearPath page to sign in. It works for 15 minutes.")
        sent = emails.send(
            compose(
                settings.code_email,
                t("{code} is your ClearPath code", code=code),
                [what],
                after_button=[t("If you didn't ask for this, you can ignore this email. Don't share the code with anyone.")],
                site=base_url,
            )
        )
        if not sent:
            change(account_id, lambda s: replace(s, code=None) if s.code == code else s)
            raise Problem(t(NOT_SENT), 502)

    def use_code(account_id: str, purpose: str, typed: str) -> AlertSettings:
        """Check a code. Each one works once."""
        typed = "".join(typed.split())
        right = False

        def update(settings: AlertSettings) -> AlertSettings:
            nonlocal right
            usable = settings.code_until > time.time() and settings.code_tries < CODE_TRIES
            if not settings.code or settings.code_for != purpose or not usable:
                raise Problem(t(NEW_CODE_NEEDED))
            right = secrets.compare_digest(typed.encode(), settings.code.encode())
            if not right:
                return replace(settings, code_tries=settings.code_tries + 1)
            settings = replace(settings, code=None)
            if purpose == "address":
                # Keep "off" if they turned alerts off and are only changing the address.
                settings = replace(
                    settings, email=settings.code_email, enabled=settings.enabled or settings.email is None
                )
            return settings

        settings = change(account_id, update)
        if not right:
            raise Problem(t("That code isn't right. Please check the newest email and try again."))
        return settings

    def set_frequency(account_id: str, every_days: int) -> None:
        if every_days and every_days not in FREQUENCIES:
            raise Problem(t("Please choose one of the options."))
        change(
            account_id,
            lambda s: replace(s, enabled=bool(every_days) and s.email is not None, every_days=every_days or s.every_days),
        )
        log.info("alert settings changed", extra={"account_id": account_id, "every_days": every_days})

    # ── The settings page ───────────────────────────────────────────────────

    def signed_in(request: Request, action: Callable[[str], str | None]) -> Response:
        """Run a form's action for the signed-in resident, then show the page again."""
        session = current_session(store, request)
        if session is None:
            return signed_out()
        try:
            done = action(session.account.account_id)
        except Problem as problem:
            if problem.status == 401:
                return signed_out()
            return settings_page(session, status=problem.status, bad=problem.text)
        return RedirectResponse(f"/alerts?done={done}" if done else "/alerts", status_code=303)

    @router.get("/alerts", response_class=HTMLResponse)
    def alerts_page(request: Request, done: str = "") -> HTMLResponse:
        session = current_session(store, request)
        return settings_page(session, good=t(DONE[done]) if done in DONE else "") if session else signed_out()

    @router.post("/alerts/address")
    def set_address(request: Request, email: str = Form(default="")) -> Response:
        def action(account_id: str) -> None:
            address = clean_address(email)
            if address is None:
                raise Problem(t("That doesn't look like an email address. Please check it."))
            send_code(account_id, "address", address)

        return signed_in(request, action)

    @router.post("/alerts/code")
    def confirm_address(request: Request, code: str = Form(default="")) -> Response:
        def action(account_id: str) -> str:
            settings = use_code(account_id, "address", code)
            return "confirmed" if settings.enabled else "saved"

        return signed_in(request, action)

    @router.post("/alerts/frequency")
    def frequency(request: Request, every_days: int = Form(default=-1)) -> Response:
        def action(account_id: str) -> str:
            set_frequency(account_id, every_days)
            return "saved"

        return signed_in(request, action)

    @router.post("/alerts/test")
    def test_email(request: Request) -> Response:
        def action(account_id: str) -> str:
            if is_sample(account_id):
                raise Problem(t(NO_EMAILS), 409)
            settings = change(account_id, lambda s: replace(s, mails_at=count_mail(s)))
            if emails is None or base_url is None or not settings.email:
                raise Problem(t("Please confirm an email address first."), 409)
            email = compose(
                settings.email,
                t("Your ClearPath alerts are working"),
                [t("This is a test. When something may be blocking your walking route, the email will look like this one.")],
                button=(t("Open ClearPath"), email_link(base_url, "/alerts/open", settings)),
                footer=[(t("Change your alerts"), email_link(base_url, "/alerts/unsubscribe", settings))],
                site=base_url,
            )
            if not emails.send(email):
                raise Problem(t(NOT_SENT), 502)
            return "tested"

        return signed_in(request, action)

    @router.post("/alerts/remove")
    def remove_address(request: Request) -> Response:
        def action(account_id: str) -> str:
            # A new token, so links in old emails stop working. The count stays, so the limit does too.
            change(
                account_id,
                lambda s: AlertSettings(account_id, secrets.token_urlsafe(24), mails_at=s.mails_at, version=s.version),
            )
            return "removed"

        return signed_in(request, action)

    # ── From links in emails ────────────────────────────────────────────────

    def from_link(a: str) -> AlertSettings | None:
        parts = split_token(a)
        settings = store.get_alerts(parts[0]) if parts else None
        if not parts or not settings or not settings.email:
            return None
        if not secrets.compare_digest(parts[1].encode(), settings.link_token.encode()):
            return None
        return settings if store.get_linked(settings.account_id) else None

    def sign_in_page(
        request: Request, settings: AlertSettings, a: str, *, sent: bool, status: int = 200, bad: str = ""
    ) -> HTMLResponse:
        token = forms.form_token(request)
        fields = _hidden("a", a) + forms.hidden(token)
        to = html.escape(mask_email(settings.email))
        send = f'<form method="post" action="/alerts/open">{fields}<div class="actions">'
        if sent:
            body = f"""<section class="card"><h1>{t("Check your email")}</h1>
<form method="post" action="/alerts/open">{fields}
 <p>{t("We sent a code to <strong>{address}</strong>. It works for 15 minutes.", address=to)}</p>
 {_code_field()}
 <div class="actions"><button>{t("Sign in")}</button></div>
</form>
<details><summary>{t("I didn't get it")}</summary><p>{t("Check your spam folder first.")}</p>
{send}<button class="secondary">{t("Send a new code")}</button></div></form></details></section>"""
        else:
            body = f"""<section class="card"><h1>{t("Sign in to see the picture")}</h1>
<p>{t(
    "Your camera's pictures show the inside of your home, so ClearPath checks that it's you. "
    "We'll email a 6-digit code to {address}.",
    address=to,
)}</p>
{send}<button>{t("Email me a code")}</button></div></form>
<p class="hint">{t("You'll stay signed in on this device. On a shared device, sign out when you're done.")}</p></section>"""
        return forms.keep(show(t("Sign in"), body, status=status, bad=bad), token)

    @router.get("/alerts/open")
    def open_alert(request: Request, a: str = "") -> Response:
        settings = from_link(a)
        if settings is None:
            return bad_link()
        session = current_session(store, request)
        if session and session.account.account_id == settings.account_id:
            return RedirectResponse("/", status_code=303)
        return sign_in_page(request, settings, a, sent=False)

    @router.post("/alerts/open")
    def sign_in_with_code(
        request: Request,
        a: str = Form(default=""),
        code: str = Form(default=""),
        form_token: str = Form(default="", max_length=200),
    ) -> Response:
        settings = from_link(a)
        if settings is None:
            return bad_link()
        if not forms.is_ours(request, form_token):
            return sign_in_page(request, settings, a, sent=bool(code), status=403, bad=t("Please try again here, on this page."))
        limiter.check_address(SIGN_IN, request)
        try:
            if not code:
                send_code(settings.account_id, "sign-in")
                return sign_in_page(request, settings, a, sent=True)
            use_code(settings.account_id, "sign-in", code)
        except Problem as problem:
            return sign_in_page(request, settings, a, sent=bool(code), status=problem.status, bad=problem.text)
        response = RedirectResponse("/", status_code=303)
        sign_in(store, response, settings.account_id)
        same_language_here(store, request, response, settings.account_id, RESIDENT_ID)
        log.info("signed in with an emailed code", extra={"account_id": settings.account_id})
        return response

    @router.get("/alerts/unsubscribe", response_class=HTMLResponse)
    def unsubscribe_page(a: str = "") -> HTMLResponse:
        settings = from_link(a)
        if settings is None:
            return bad_link()
        return show(
            t("Change your alerts"),
            f"""<section class="card"><h1>{t("Change your alerts")}</h1>
<form method="post" action="/alerts/unsubscribe?a={html.escape(a)}">
 <p>{t("How often should ClearPath email {address} about possible obstructions?", address=html.escape(mask_email(settings.email)))}</p>
 {_frequency_fields(settings)}
 <div class="actions"><button>{t("Save")}</button></div>
</form></section>""",
        )

    @router.post("/alerts/unsubscribe", response_class=HTMLResponse)
    def unsubscribe(a: str = "", every_days: int = Form(default=0)) -> HTMLResponse:
        # A mail app's own button sends no choice, which means off.
        settings = from_link(a)
        if settings is None:
            return bad_link()
        try:
            set_frequency(settings.account_id, every_days)
        except Problem as problem:
            return show(t("Not saved"), f"<h1>{t("That wasn't saved")}</h1>", status=problem.status, bad=problem.text)
        if every_days:
            text = f"<h1>{t('Saved')}</h1><p>{t(FREQUENCIES[every_days])}.</p>"
        else:
            text = translated(
                "<h1>[[Alert emails are off]]</h1><p>[[ClearPath won't email you about possible obstructions. "
                "It still checks your walking route, and you can look at any time.]]</p>"
            )
        later_on = translated('<p>[[You can change this at any time in <a href="/alerts">your alert settings</a>.]]</p>')
        return show(t("Saved"), f'<section class="card">{text}{later_on}</section>')

    return router
