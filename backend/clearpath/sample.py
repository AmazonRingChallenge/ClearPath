"""A made-up home to look around in, so that nobody needs a camera and something in the way to see
what ClearPath does. Ring's reviewers use it, and so can anyone who has just connected.

  POST /sample         make one for this browser, or go back to the one it has
  POST /sample/leave   back to the resident's own home

A sample home is an account of its own, with its own sign-in cookie next to the resident's (sessions.py).
Every page works on it as on any other home, and what is changed there is saved, but

  its id starts with "sample-", which no Ring account has, and holds when it was made
  it isn't connected to Ring, so it gets no events, refreshes or reminders (store.put_sample)
  its cameras and pictures are the ones here, never from Ring or the bucket
  no email leaves it, because anyone could type a stranger's address
  it is deleted when it's left. Otherwise it can't be opened after a day, and the database then deletes
  all of it (store.sample_until)

Every page of it says that it's a sample (pages.render), and so does each picture.
"""

from __future__ import annotations

import secrets
import time
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse

from .family import new_member
from .i18n import later, t
from .images import ImageStore
from .limits import SAMPLE, Limiter
from .pages import signed_out
from .sessions import current_session, sign_in, sign_out
from .store import AlertSettings, Camera, Finding, RouteWatch, Store, Task, TokenRecord, WalkingRoute, WatchedThing
from .store import SAMPLE_PREFIX, is_sample, sample_made_at

NO_EMAILS = later("This is a sample home, so ClearPath sends no emails from it.")

MINUTE, HOUR, DAY = 60, 60 * 60, 24 * 60 * 60
HALLWAY, KITCHEN, PORCH = "sample-hallway", "sample-kitchen", "sample-porch"

# How long before the sample was made each picture was "taken".
APPROVED = 20 * DAY
PICTURES = {
    HALLWAY: {
        5 * MINUTE: "hallway-box",
        1 * HOUR: "hallway-box",
        2 * HOUR: "hallway-box",
        3 * HOUR: "hallway-box",
        9 * HOUR: "hallway-clear",
        20 * HOUR: "hallway-evening",
        2 * DAY: "hallway-clear",
        APPROVED: "hallway-clear",
    },
    KITCHEN: {
        12 * MINUTE: "kitchen-clear",
        4 * HOUR: "kitchen-clear",
        26 * HOUR: "kitchen-clear",
        APPROVED: "kitchen-clear",
    },
}
ROUTES = {
    HALLWAY: [(0.39, 0.45), (0.61, 0.45), (0.8, 0.95), (0.2, 0.95)],
    KITCHEN: [(0.36, 0.44), (0.64, 0.44), (0.78, 0.95), (0.22, 0.95)],
}
THE_BOX = [0.43, 0.56, 0.65, 0.83]
THE_BOX_SPOT = "sample"  # instead of a mask (obstructions.py): only used to tell things apart
# What was in the way before: where, what, how long ago, for how long, and who took care of it.
EARLIER = [
    (HALLWAY, "shoes", [0.36, 0.7, 0.5, 0.82], 3 * DAY, 2 * HOUR, "family"),
    (KITCHEN, "chair", [0.55, 0.5, 0.72, 0.8], 5 * DAY, 5 * HOUR, "resident"),
    (HALLWAY, "shoes", [0.38, 0.68, 0.52, 0.8], 8 * DAY, 1 * HOUR, "family"),
    (HALLWAY, "shoes", [0.35, 0.72, 0.49, 0.84], 12 * DAY, 3 * HOUR, "resident"),
]


def _ms(account_id: str, ago: int) -> int:
    return (sample_made_at(account_id) - ago) * 1000


@lru_cache(maxsize=None)
def _file(name: str) -> bytes:
    return (Path(__file__).parent / "sample_pictures" / f"{name}.jpg").read_bytes()


def cameras() -> dict[str, dict]:
    """What Ring would answer (walking_routes.ring_cameras)."""
    fine = {"encrypted": False, "motion_off": False}
    return {
        HALLWAY: {"name": t("Hallway"), "online": True, **fine},
        KITCHEN: {"name": t("Kitchen"), "online": True, **fine},
        PORCH: {"name": t("Front porch"), "online": False, **fine},
    }


class SampleImages:
    """The real pictures, and for a sample home the drawn ones. Nothing of a sample is ever saved in the bucket."""

    def __init__(self, images: ImageStore, store: Store) -> None:
        self._images, self._store = images, store

    def __getattr__(self, name: str):
        return getattr(self._images, name)

    def _off(self, account_id: str) -> set[str]:
        return {c.camera for c in self._store.list_cameras(account_id) if c.off}

    def list_pictures(self, account_id: str) -> list[tuple[str, int]]:
        if not is_sample(account_id):
            return self._images.list_pictures(account_id)
        off = self._off(account_id)
        return [(c, _ms(account_id, ago)) for c, taken in PICTURES.items() if c not in off for ago in taken if ago != APPROVED]

    def get_picture(self, account_id: str, camera: str, taken_ms: int) -> bytes | None:
        if not is_sample(account_id):
            return self._images.get_picture(account_id, camera, taken_ms)
        name = PICTURES.get(camera, {}).get(sample_made_at(account_id) - taken_ms // 1000)
        return _file(name) if name and taken_ms % 1000 == 0 and camera not in self._off(account_id) else None

    def get_reference(self, account_id: str, camera: str, taken_ms: int) -> bytes | None:
        read = self.get_picture if is_sample(account_id) else self._images.get_reference
        return read(account_id, camera, taken_ms)

    def put_reference(self, account_id: str, camera: str, taken_ms: int, content: bytes) -> None:
        if not is_sample(account_id):
            self._images.put_reference(account_id, camera, taken_ms, content)

    def delete_reference(self, account_id: str, camera: str, taken_ms: int) -> None:
        if not is_sample(account_id):
            self._images.delete_reference(account_id, camera, taken_ms)


def make_sample(store: Store) -> str:
    """A new sample home. Its account id."""
    now = int(time.time())
    account_id = f"{SAMPLE_PREFIX}{now}-{secrets.token_hex(8)}"
    store.put_sample(TokenRecord(account_id, "", "", 0, now, t("Sample home"), installed_at=now))

    for camera, about in list(cameras().items())[:2]:
        store.put_camera(Camera(account_id, camera, about["name"]))
        since = now - APPROVED
        route = WalkingRoute(
            account_id, camera, since * 1000, ROUTES[camera], since, created_ms=since * 1000, first_saved_at=since
        )
        store.put_route(route)
        newest = _ms(account_id, min(PICTURES[camera]))
        watch = RouteWatch(account_id, camera, route.version, newest, checked_ms=newest, version=1)
        if camera == HALLWAY:
            first, flagged = _ms(account_id, 3 * HOUR), _ms(account_id, 2 * HOUR)
            box = WatchedThing(THE_BOX_SPOT, first, newest, newest, (0, 0), THE_BOX, sightings=4, flagged_ms=flagged, name="box", looks=99)
            watch.things.append(box)
            store.put_finding(Finding(account_id, watch.finding_id(box), camera, first, flagged, newest, THE_BOX, name="box"))
        store.put_watch(watch, expected_version=0)

    helper, _ = new_member(account_id, "Sam", t("Sample home"), [HALLWAY, KITCHEN], pictures=True, email=None)
    helper.created_at, helper.joined_at, helper.seen_at = now - 19 * DAY, now - 19 * DAY, now - 2 * HOUR
    helper.invite_hash = None
    store.add_member(helper)

    for camera, name, spot, ago, lasted, who in EARLIER:
        first, ended = _ms(account_id, ago), _ms(account_id, ago - lasted)
        flagged = first + 10 * MINUTE * 1000
        finding = Finding(account_id, f"{flagged}-sample", camera, first, flagged, ended, spot, ended, "cleared", name=name)
        store.put_finding(finding)
        by = helper.member_id if who == "family" else ""
        store.put_task(Task(account_id, finding.id, "resolved", by, ended, now + DAY, version=1), expected_version=0)

    store.put_alerts(AlertSettings(account_id, secrets.token_urlsafe(24), email="resident@example.com", enabled=True))
    return account_id


def create_router(store: Store, limiter: Limiter) -> APIRouter:
    router = APIRouter()

    @router.post("/sample")
    def open_sample(request: Request) -> Response:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = RedirectResponse("/", status_code=303)
        if not is_sample(session.account.account_id):
            limiter.check(SAMPLE, session.account.account_id)
            sign_in(store, response, make_sample(store))
        return response

    @router.post("/sample/leave")
    def leave_sample(request: Request) -> Response:
        response = RedirectResponse("/", status_code=303)
        session = current_session(store, request)
        if session and is_sample(session.account.account_id):
            sign_out(store, response, session)
            store.unlink(session.account.account_id)
            store.delete_account(session.account.account_id)
        return response

    return router
