"""Sending email. Used for alerts, sign-in links and invites, so nothing here knows about those.

    sender = make_email_sender(settings)      # None when email isn't set up
    accepted = sender.send(compose("jane@example.com", "Subject", ["A paragraph."], button=("Open", url)))

Email goes out through Amazon SES. In the SES sandbox, every recipient has to be verified
in the SES console too; anyone else is refused, and `send` returns False.

An email is a copy we can never delete, so never put a camera picture in one. Link to a
page that needs a sign-in instead.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from .config import Settings
from .i18n import current_language, later, t

log = logging.getLogger(__name__)

NOT_MEDICAL = later(
    "ClearPath is not a medical device and does not prevent falls. "
    "It points out possible obstructions so they can be checked."
)

# Deliberately strict: one plain address, with nothing that could add a recipient or a header.
_ADDRESS = re.compile(r"[A-Za-z0-9._%+'-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}")


def clean_address(text: str) -> str | None:
    """The address in lower case, or None if it isn't one."""
    address = text.strip().lower()
    return address if len(address) <= 254 and _ADDRESS.fullmatch(address) else None


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    text: str
    html: str
    # Mail apps show their own Unsubscribe button and POST to this when it's pressed.
    unsubscribe_url: str | None = None


class EmailSender(Protocol):
    def send(self, email: Email) -> bool: ...  # whether it was accepted for delivery


class MemoryEmailSender:
    """Tests and local runs: keeps emails instead of sending them."""

    def __init__(self) -> None:
        self.sent: list[Email] = []

    def send(self, email: Email) -> bool:
        self.sent.append(email)
        return True


class SesEmailSender:
    def __init__(self, from_address: str, client=None) -> None:
        if client is None:
            import boto3
            from botocore.config import Config

            # The API has 29 seconds in all, so don't wait long for SES.
            client = boto3.client("sesv2", config=Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 2}))
        self.client = client
        self.from_address = from_address

    def send(self, email: Email) -> bool:
        from botocore.exceptions import BotoCoreError, ClientError

        message = {
            "Subject": {"Data": email.subject, "Charset": "UTF-8"},
            "Body": {
                "Text": {"Data": email.text, "Charset": "UTF-8"},
                "Html": {"Data": email.html, "Charset": "UTF-8"},
            },
        }
        if email.unsubscribe_url:
            message["Headers"] = [
                {"Name": "List-Unsubscribe", "Value": f"<{email.unsubscribe_url}>"},
                {"Name": "List-Unsubscribe-Post", "Value": "List-Unsubscribe=One-Click"},
            ]
        try:
            result = self.client.send_email(
                FromEmailAddress=f"ClearPath <{self.from_address}>",
                Destination={"ToAddresses": [email.to]},
                Content={"Simple": message},
            )
        except ClientError as exc:
            # SES's own message can contain the address, so log only the kind of error.
            code = exc.response.get("Error", {}).get("Code")
            log.error("email not sent: SES refused it", extra={"reason": code})
            return False
        except BotoCoreError as exc:
            log.error("email not sent: SES can't be reached", extra={"reason": type(exc).__name__})
            return False
        log.info("email sent", extra={"message_id": result.get("MessageId")})
        return True


def make_email_sender(settings: Settings) -> EmailSender | None:
    """None until both the sender address and the public address of the site are set."""
    if not settings.email_from or not settings.base_url:
        return None
    return SesEmailSender(settings.email_from)


# ── Layout ─────────────────────────────────────────────────────────────────

# Mail apps drop <style> blocks and custom fonts, so styles are inline and kept to basics.
_HTML = """<!DOCTYPE html>
<html lang="{language}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{subject}</title></head>
<body style="margin:0;padding:0;background:{background}">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:32px 16px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;font-family:-apple-system,'Segoe UI',Helvetica,Arial,sans-serif;color:{ink}">
<tr><td style="padding:0 8px 16px;font-size:20px;font-weight:700;color:{ink}">{logo}</td></tr>
<tr><td style="padding:32px;background:#ffffff;border-radius:20px;font-size:18px;line-height:1.6">
<h1 style="margin:0 0 16px;font-size:26px;line-height:1.25">{heading}</h1>
{body}</td></tr>
<tr><td style="padding:20px 8px;font-size:15px;line-height:1.6;color:{muted}">{footer}</td></tr>
</table></td></tr></table></body></html>"""

# The palette of static/app.css.
_COLORS = {"background": "#f3f3f4", "ink": "#1b1c1e", "muted": "#5a5d64", "accent": "#ff7a2e"}


def compose(
    to: str,
    subject: str,
    paragraphs: Sequence[str],
    *,
    button: tuple[str, str] | None = None,  # label, address
    after_button: Sequence[str] = (),
    footer: Sequence[str | tuple[str, str]] = (),  # lines; a tuple is a link: label, address
    unsubscribe_url: str | None = None,
    site: str | None = None,  # ClearPath's public address, where the logo is. Without it the name is written out.
) -> Email:
    """An email in ClearPath's look, as text and HTML. Everything passed in is plain text, already in
    the language of whoever gets it."""

    def paragraph(text: str) -> str:
        return f'<p style="margin:0 0 16px">{html.escape(text)}</p>\n'

    parts = [paragraph(p) for p in paragraphs]
    lines = [subject, *paragraphs]
    if button:
        label, url = button
        parts.append(
            f'<p style="margin:24px 0"><a href="{html.escape(url)}" style="display:inline-block;padding:14px 28px;'
            f'background:{_COLORS["accent"]};color:#1d0c02;border-radius:999px;font-weight:600;'
            f'text-decoration:none">{html.escape(label)}</a></p>\n'
        )
        lines.append(f"{label}:\n{url}")
    parts += [paragraph(p) for p in after_button]
    lines += after_button

    foot = []
    for line in (*footer, t(NOT_MEDICAL)):
        if isinstance(line, tuple):
            label, url = line
            foot.append(f'<a href="{html.escape(url)}" style="color:{_COLORS["muted"]}">{html.escape(label)}</a>')
            lines.append(f"{label}: {url}")
        else:
            foot.append(html.escape(line))
            lines.append(line)
    logo = "ClearPath"
    if site:
        # A PNG, because mail apps don't show SVG. The name is there for apps that block pictures.
        logo = (
            f'<img src="{html.escape(site)}/static/logo-email.png" alt="ClearPath" width="164" height="44" '
            f'style="display:block;border:0">'
        )
    page = _HTML.format(
        language=current_language(),
        logo=logo,
        subject=html.escape(subject),
        heading=html.escape(subject),
        body="".join(parts),
        footer="<br>".join(foot),
        **_COLORS,
    )
    return Email(to, subject, "\n\n".join(lines) + "\n", page, unsubscribe_url)
