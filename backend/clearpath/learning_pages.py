"""Telling ClearPath it was wrong, what it has learned, and what keeps turning up.

  POST /api/mistake          about one finding: nothing was there, it belongs there, or the name is wrong
  GET  /learned              every lesson, each with a button to take it back
  GET  /api/learned
  POST /api/learned/forget
  GET  /api/habits           tips for the home page
  POST /api/habits/hide

Only the resident can do any of this. learning.py says what the lessons do.
"""

import logging
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .deletion import forget_if_gone
from .i18n import t
from .learning import MAX_LESSONS, apply_lessons, habits
from .pages import NAV, PRIVATE, load, render, signed_out
from .places import Places
from .sessions import Session, current_session, renew, session_required
from .store import Finding, Lesson, RouteWatch, Store
from .things import THINGS
from .walking_routes import require_json

log = logging.getLogger(__name__)


class MistakeInput(BaseModel):
    finding: str = Field(max_length=100)
    kind: Literal["nothing", "belongs", "name"]
    name: str | None = Field(default=None, max_length=40)  # for "name"; None if it isn't on the list


class LessonInput(BaseModel):
    id: str = Field(max_length=150)


def create_router(store: Store) -> APIRouter:
    router = APIRouter()
    SignedIn = Annotated[Session, Depends(session_required(store))]
    json_only = [Depends(require_json)]

    def still_linked(account_id: str) -> None:
        if forget_if_gone(store, None, account_id):
            raise HTTPException(401, t("Please sign in again."))

    def change_watches(account_id: str, camera: str, change) -> None:
        """Run `change` on what is being watched on each of the camera's routes, and save it. If this
        loses to new pictures every time, the next picture applies the lesson anyway."""
        for route in store.list_routes(account_id):
            if route.camera != camera:
                continue
            for _ in range(5):
                watch = store.get_watch(account_id, camera, route.route_id)
                if watch is None or not change(watch):
                    break
                version, watch.version = watch.version, watch.version + 1
                if store.put_watch(watch, expected_version=version):
                    break

    def dismiss(finding: Finding, now_ms: int) -> None:
        if not store.end_finding(finding.account_id, finding.id, now_ms, "dismissed"):
            store.change_finding(finding.account_id, finding.id, ended="dismissed")

    @router.post("/api/mistake", dependencies=json_only)
    def mistake(session: SignedIn, body: MistakeInput) -> dict:
        account_id = session.account.account_id
        finding = store.get_finding(account_id, body.finding)
        if finding is None:
            raise HTTPException(404, t("This is no longer on the list."))
        name = body.name if body.kind == "name" else finding.name
        if name is not None and name not in THINGS:
            raise HTTPException(422, t("Choose a name from the list."))
        now_ms = int(time.time() * 1000)
        # One of each per finding, so pressing twice changes nothing.
        prefix = "name" if body.kind == "name" else "spot"
        lesson = Lesson(
            account_id, f"{prefix}-{finding.id}", body.kind, now_ms, finding.camera, finding.box, finding.look, name
        )
        store.put_lesson(lesson)
        lessons = store.list_lessons(account_id)
        for old in lessons[MAX_LESSONS:]:
            store.delete_lesson(account_id, old.id)
        lessons = lessons[:MAX_LESSONS]

        if body.kind == "name":
            store.change_finding(account_id, finding.id, name=name)

            def rename(watch: RouteWatch) -> bool:
                those = [t for t in watch.things if t.flagged_ms and watch.finding_id(t) == finding.id]
                for thing in those:
                    thing.name, thing.looks = name, 99  # no more guessing
                return bool(those)

            change_watches(account_id, finding.camera, rename)
        else:
            dismiss(finding, now_ms)

            def quiet(watch: RouteWatch) -> bool:
                this = [t for t in watch.things if t.flagged_ms and watch.finding_id(t) == finding.id]
                for thing in this:
                    thing.quiet = lesson.id  # even if no look was kept of it
                # Where routes cross, the same thing can be on another one too.
                others = [i for i in apply_lessons(watch, lessons) if i != finding.id]
                for other in others:
                    store.end_finding(account_id, other, now_ms, "dismissed")
                return bool(this or others)

            change_watches(account_id, finding.camera, quiet)
        still_linked(account_id)
        log.info("mistake reported", extra={"account_id": account_id, "finding": finding.id, "kind": body.kind})
        return {"status": "saved", "remembered": bool(finding.look)}

    @router.get("/learned", response_class=HTMLResponse)
    def learned_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(t("What ClearPath has learned"), load("learned.html"), active="settings", nav=NAV, scripts=["learned.js"])
        renew(store, response, session)
        return response

    @router.get("/api/learned")
    def learned(session: SignedIn, response: Response) -> dict:
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        places = Places(store, account_id)
        several = len(places.cameras) > 1
        return {
            "lessons": [
                {
                    "id": x.id,
                    "kind": x.kind,
                    "name": x.name,
                    "at_ms": x.at_ms,
                    "where": places.camera(x.camera) if several else "",
                }
                for x in store.list_lessons(account_id)
                if x.kind != "habit"
            ]
        }

    @router.post("/api/learned/forget", dependencies=json_only)
    def forget(session: SignedIn, body: LessonInput) -> dict:
        # The next picture shows whether the thing is still there, and points it out again if so.
        store.delete_lesson(session.account.account_id, body.id)
        log.info("lesson forgotten", extra={"account_id": session.account.account_id})
        return {"status": "forgotten"}

    @router.get("/api/habits")
    def list_habits(session: SignedIn, response: Response) -> dict:
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        found = habits(store.list_findings(account_id), store.list_lessons(account_id), int(time.time() * 1000))
        return {"habits": [{"id": h.id, "title": h.title, "text": h.text, "link": h.link} for h in found]}

    @router.post("/api/habits/hide", dependencies=json_only)
    def hide_habit(session: SignedIn, body: LessonInput) -> dict:
        account_id = session.account.account_id
        now_ms, lessons = int(time.time() * 1000), store.list_lessons(account_id)
        # Only a tip that is shown now, so nobody can fill the list with others.
        if body.id not in {h.id for h in habits(store.list_findings(account_id), lessons, now_ms)}:
            if body.id in {x.id for x in lessons if x.kind == "habit"}:
                return {"status": "hidden"}  # pressed twice
            raise HTTPException(422, t("That isn't a tip."))
        store.put_lesson(Lesson(account_id, body.id, "habit", now_ms))
        for old in store.list_lessons(account_id)[MAX_LESSONS:]:
            store.delete_lesson(account_id, old.id)
        still_linked(account_id)
        return {"status": "hidden"}

    @router.get("/api/names")
    def names(session: SignedIn) -> dict:
        return {"names": list(THINGS)}

    return router
