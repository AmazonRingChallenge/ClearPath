"""Turning the AI check on or off (what it does is in ai_check.py and obstructions.py).

  GET  /ai        the page, with what is sent and to whom
  GET  /api/ai    the resident's choice, and how the last check went
  PUT  /api/ai    change it

Only the resident can, and it's off until they do. The routes only exist when a model is set up.
"""

import logging
import time
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .deletion import forget_if_gone
from .i18n import t
from .pages import NAV, PRIVATE, load, render, signed_out
from .sessions import Session, current_session, renew, session_required
from .store import AiSettings, Store
from .walking_routes import require_json

log = logging.getLogger(__name__)


class ChoiceInput(BaseModel):
    on: bool


def create_router(store: Store) -> APIRouter:
    router = APIRouter()
    SignedIn = Annotated[Session, Depends(session_required(store))]

    def state(account_id: str) -> dict:
        settings = store.get_ai(account_id) or AiSettings(account_id)
        return {"on": settings.on, "last_ms": settings.last_ms or None, "last_ok": settings.last_ok}

    @router.get("/ai", response_class=HTMLResponse)
    def page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(t("AI check"), load("ai.html"), active="settings", nav=NAV, scripts=["ai.js"])
        renew(store, response, session)
        return response

    @router.get("/api/ai")
    def read(session: SignedIn, response: Response) -> dict:
        response.headers.update(PRIVATE)
        return state(session.account.account_id)

    @router.put("/api/ai", dependencies=[Depends(require_json)])
    def choose(session: SignedIn, body: ChoiceInput) -> dict:
        account_id = session.account.account_id
        for _ in range(5):
            settings = store.get_ai(account_id) or AiSettings(account_id)
            if settings.on == body.on or store.put_ai(replace(settings, on=body.on, chosen_ms=int(time.time() * 1000))):
                break
        else:
            raise HTTPException(409, t("Something else was being saved at the same time. Please try again."))
        if forget_if_gone(store, None, account_id):
            raise HTTPException(401, t("Please sign in again."))
        log.info("AI check changed", extra={"account_id": account_id, "on": body.on})
        return state(account_id)

    return router
