"""The privacy policy, terms and support pages, which Ring asks every app to have.

  GET /privacy   what is kept, for how long, who gets it, how to have it deleted
  GET /terms     what ClearPath is and isn't
  GET /support   how to reach a person

Who runs ClearPath, how to reach them, and the date of the texts come from the settings (config.py).
Until the date is set, the policy and the terms say that they are drafts. When what ClearPath stores changes, change
templates/privacy.html with it, then the date. The date goes with each new connection as what the
resident agreed to.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from .i18n import t
from .pages import MONTHS, load, render
from .cameras import PREVIEW_DAYS
from .store import FINDING_DAYS


@dataclass(frozen=True)
class Legal:
    operator: str | None = None
    support_email: str | None = None
    policy_date: str | None = None  # YYYY-MM-DD

    @property
    def date(self) -> date | None:
        try:
            return date.fromisoformat(self.policy_date or "")
        except ValueError:
            return None

    @property
    def version(self) -> str:
        return self.date.isoformat() if self.date else "draft"


def create_router(legal: Legal) -> APIRouter:
    router = APIRouter()

    def page(title: str, name: str) -> HTMLResponse:
        if legal.date:
            top = t("{month} {day}, {year}", month=t(MONTHS[legal.date.month - 1]), day=legal.date.day, year=legal.date.year)
            top = f'<p class="hint">{t("Last updated: {date}", date=top)}</p>'
        else:
            top = f'<p class="note attention">{t("This is a draft. It still has to be approved before ClearPath is released.")}</p>'
        if legal.support_email:
            address = html.escape(legal.support_email)
            contact = f'<a href="mailto:{address}">{address}</a>'
        else:
            contact = f"<strong>{t('(contact address to be added)')}</strong>"
        operator = html.escape(legal.operator) if legal.operator else f"<strong>{t('(business name to be added)')}</strong>"
        body = load(name).replace("{camera_help}", load("camera-help.html")).replace("{sample_offer}", load("sample-offer.html"))
        for field, value in {
            "{top}": top,
            "{contact}": contact,
            "{operator}": operator,
            "{finding_days}": str(FINDING_DAYS),
            "{preview_days}": str(PREVIEW_DAYS),
        }.items():
            body = body.replace(field, value)
        return render(title, body)

    @router.get("/privacy", response_class=HTMLResponse)
    def privacy() -> HTMLResponse:
        return page(t("Privacy policy"), "privacy.html")

    @router.get("/terms", response_class=HTMLResponse)
    def terms() -> HTMLResponse:
        return page(t("Terms of use"), "terms.html")

    @router.get("/support", response_class=HTMLResponse)
    def support() -> HTMLResponse:
        return page(t("Help and contact"), "support.html")

    return router
