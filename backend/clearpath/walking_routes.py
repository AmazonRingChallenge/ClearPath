"""The page where the resident approves clear pictures and draws walking routes on them.

  GET  /routes          the page
  POST /sign-out
  GET  /api/cameras     each camera's name, saved pictures and routes
  GET  /api/cameras/ring    the cameras Ring lets ClearPath see, what they are called there, and which are online
  POST /api/camera      choose a camera, rename it, or turn it off or on
  GET  /api/picture     one saved picture
  GET  /api/reference   an approved picture
  GET  /api/route/new-view  after the camera moved: a new picture, and where the route is in it
  PUT  /api/route       approve a picture and save the route drawn on it, new or changed
  POST /api/route/name  rename a route
  POST /api/route/remove
  POST /api/clear       approve another picture of the same route, taken in different light
  POST /api/clear/remove    take that back

A request about a route names its camera and `route`, the id from /api/cameras. One that changes a
route also sends the `version` that was on the screen, so that a change made meanwhile in another
window isn't undone without anyone noticing. Changes to one account happen one at a time (`editing`).

ClearPath only saves pictures from cameras that were chosen here (cameras.py).

Pictures show the inside of a home. Every request here needs a session, and the
account always comes from that session, never from the browser's input. Pictures
pass through this API, so there are no S3 links that would work for anyone else.
"""

import logging
import re
import secrets
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from .cameras import PREVIEW_SECONDS, choices_about, device_of, is_chosen
from .deletion import forget_if_gone
from .family import clean_name
from .i18n import later, t
from .detection import UnreadablePicture
from .images import ImageStore, camera_id
from . import sample
from .limits import NEW_VIEW, Limiter, limits_for
from .locks import EDIT, held
from .locks import NEW_VIEW as NEW_VIEW_LOCK
from .locks import Busy
from .new_view import Scene, suggest, where_now
from .pages import NAV, PRIVATE, load, render, signed_out
from .places import DEFAULT_ROUTE, Places, end_findings, forget_camera, forget_route, shown
from .ring_client import RelinkRequired, RingClient, RingError
from .sessions import Session, current_session, renew, session_required, sign_out
from .store import FIRST_ROUTE, Camera, RouteWatch, Store, WalkingRoute, is_sample
from .things import phrase
from .tokens import ask_ring

log = logging.getLogger(__name__)

# Ring's watermark covers the top corners of every picture (about 11% of the height).
# routes.js uses the same limit.
TOP_BAND = 0.12
MIN_CORNERS, MAX_CORNERS = 3, 20
MIN_AREA = 0.005  # share of the picture
MAX_ALSO_CLEAR = 4  # approved pictures besides the one the route was drawn on
# One picture can fail to line up because someone is close to the camera.
MOVED_AFTER = 2
# A picture that still hasn't been compared after this long: checking is held up.
BEHIND_MS = 30 * 60 * 1000
MAX_PICTURES = 300  # for each camera, the newest ones; more than anyone scrolls through

_CAMERA = re.compile(r"[A-Za-z0-9_.~%-]+(/[A-Za-z0-9_.~%-]+)?")

NEW_ROUTE = "new"  # instead of a route id, to add one

CHANGED = later("This route was changed in another window. Reload the page to see it, then try again.")

Point = tuple[float, float]


class WhichRoute(BaseModel):
    camera: str = Field(max_length=500)
    route: str = Field(default=FIRST_ROUTE, max_length=20)
    version: str | None = Field(default=None, max_length=40)  # of the route that was on the screen


class RouteInput(WhichRoute):
    name: str | None = Field(default=None, max_length=200)  # None keeps the name it has
    taken_ms: int = Field(gt=0)
    # Corners as shares of the picture's width and height, so the size doesn't matter.
    points: list[Point] = Field(min_length=MIN_CORNERS, max_length=MAX_CORNERS)
    # The resident ticked "the route is clear in this picture".
    approved: bool


class RouteNameInput(WhichRoute):
    name: str = Field(max_length=200)


class CameraInput(BaseModel):
    camera: str = Field(max_length=500)
    name: str | None = Field(default=None, max_length=200)
    off: bool | None = None
    use: bool = False  # choose it: pictures may be saved from now on


class PictureInput(WhichRoute):
    taken_ms: int = Field(gt=0)


class ClearInput(PictureInput):
    # The resident confirmed that nothing is in the way in this picture.
    approved: bool


def _side(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    return _side(a, b, c) * _side(a, b, d) < 0 and _side(c, d, a) * _side(c, d, b) < 0


def route_problem(points: list[Point]) -> str | None:
    """Why this shape can't be a route, in words for the resident. None if it's fine."""
    # Written so that NaN fails too.
    if not all(0 <= x <= 1 and 0 <= y <= 1 for x, y in points):
        return t("Keep every corner inside the picture.")
    if any(y < TOP_BAND for _, y in points):
        return t("Keep the route below the shaded strip at the top of the picture.")
    n = len(points)
    edges = [(points[i], points[(i + 1) % n]) for i in range(n)]
    if any(_cross(*edges[i], *edges[j]) for i in range(n) for j in range(i + 1, n)):
        return t("The edges of the route cross each other. Move the corners so they don't.")
    area = abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in edges)) / 2
    if area < MIN_AREA:
        return t("The route is too small. Move the corners apart so it covers the floor people walk on.")
    return None


@contextmanager
def editing(store: Store, account_id: str) -> Iterator[None]:
    """One change at a time for each account, so that two can't both see the last free place, or save
    over each other."""
    try:
        with held(store, account_id, EDIT, seconds=60, wait=6):
            yield
    except Busy:
        raise HTTPException(409, t("Something else was being saved at the same time. Please try again.")) from None


def _status(route: WalkingRoute, watch: RouteWatch | None, pictures: list[int]) -> dict | None:
    """What the page shows about a route. None until a picture has been compared with it."""
    current = watch if watch and watch.route_version == route.version else None
    now_ms = int(time.time() * 1000)
    since = max(current.last_ms if current else 0, route.updated_at * 1000)
    behind = any(since < ms < now_ms - BEHIND_MS for ms in pictures)
    if current is None:
        return {"behind": True, "checked_ms": None, "problem": None, "obstructions": [], "watching": 0} if behind else None
    problem = watch.problem if watch.problem != "moved" or watch.problem_count >= MOVED_AFTER else None
    flagged = [t for t in watch.things if t.flagged_ms and not t.doubted]
    return {
        "behind": behind,
        "checked_ms": watch.checked_ms or None,
        "problem": problem,
        "obstructions": [
            {
                "id": watch.finding_id(t),  # the same as in /api/history and /api/tasks
                "box": t.box,
                "first_ms": t.first_ms,
                "seen_ms": t.seen_ms,
                "sightings": t.sightings,
                "name": t.name,
                "phrase": phrase(t.name),
            }
            for t in flagged
        ],
        "glare_gone": watch.glare_gone and not problem,
        "doubted": sum(t.doubted for t in watch.things),  # the AI saw nothing there; they are in the history
        "watching": sum(not t.flagged_ms and not t.quiet and not t.faint for t in watch.things),
    }


def _route(route: WalkingRoute, watch: RouteWatch | None, pictures: Sequence[int] = ()) -> dict:
    return {
        "id": route.route_id,
        "version": route.version,
        "name": shown(route.name or DEFAULT_ROUTE),
        "taken_ms": route.taken_ms,
        "points": route.points,
        "also_clear": route.also_clear,
        "status": _status(route, watch, pictures),
    }


def _check_camera(camera: str) -> str:
    if not _CAMERA.fullmatch(camera):
        raise HTTPException(404, t("Camera not found."))
    return camera


def _check_name(name: str) -> str:
    # The same rule as for people's names, because these can be in emails too.
    cleaned = clean_name(name)
    if cleaned is None:
        raise HTTPException(422, t("Check the name. Use letters and spaces, up to 40 characters."))
    return cleaned


def require_json(request: Request) -> None:
    # Another website can't send this type without permission, which we never give.
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, t("Send JSON."))


def create_router(store: Store, images: ImageStore | None, ring: RingClient, limiter: Limiter) -> APIRouter:
    router = APIRouter()

    def require_images() -> ImageStore:
        if images is None:
            log.error("CLEARPATH_IMAGES_BUCKET is not set, so pictures can't be shown")
            raise HTTPException(503, t("Pictures aren't available right now."))
        return images

    def all_places(images: ImageStore, account_id: str) -> Places:
        return Places(store, account_id, {camera for camera, _ in images.list_pictures(account_id)})

    def find_route(account_id: str, which: WhichRoute) -> WalkingRoute:
        wanted = _check_camera(which.camera), which.route
        for route in store.list_routes(account_id):
            if (route.camera, route.route_id) == wanted:
                if which.version and which.version != route.version:
                    raise HTTPException(409, t(CHANGED))
                return route
        raise HTTPException(404, t("This route isn't there any more. Reload the page to see your routes."))

    def still_linked(account_id: str, images: ImageStore) -> None:
        if forget_if_gone(store, images, account_id):
            raise HTTPException(401, t("Please sign in again."))

    def drop_references(images: ImageStore, account_id: str, camera: str, pictures: set[int]) -> None:
        """Delete approved pictures, except those another route on this camera also uses."""
        used = {ms for r in store.list_routes(account_id) if r.camera == camera for ms in (r.taken_ms, *r.also_clear)}
        for taken_ms in pictures - used:
            images.delete_reference(account_id, camera, taken_ms)

    def keep_reference(images: ImageStore, account_id: str, camera: str, taken_ms: int) -> None:
        # The saved picture is deleted after a few days, so keep a copy of the approved one.
        # When only the drawing changes, the copy is already there and the original may be gone.
        if images.get_reference(account_id, camera, taken_ms) is None:
            content = images.get_picture(account_id, camera, taken_ms)
            if content is None:
                raise HTTPException(404, t("This picture is no longer available. Please choose another one."))
            images.put_reference(account_id, camera, taken_ms, content)

    def put_route(images: ImageStore, route: WalkingRoute, dismissed_ms: int | None = None) -> None:
        old = store.put_route(route)
        # ClearPath starts watching afresh, so what it had found ends here.
        now_ms = int(time.time() * 1000)
        shown_there = {f.id for f in store.list_findings(route.account_id) if f.seen_ms == dismissed_ms}
        end_findings(store, route, now_ms, "dismissed", only=shown_there)
        end_findings(store, route, now_ms, "restarted")
        still_linked(route.account_id, images)
        if old:
            drop_references(images, route.account_id, route.camera, {old.taken_ms, *old.also_clear})

    SignedIn = Annotated[Session, Depends(session_required(store))]
    Images = Annotated[ImageStore, Depends(require_images)]

    @router.get("/routes", response_class=HTMLResponse)
    def routes_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render(t("Walking route"), load("routes.html").replace("{camera_help}", load("camera-help.html")), active="route", nav=NAV, scripts=["routes.js"])
        renew(store, response, session)
        return response

    @router.post("/sign-out")
    def sign_out_route(request: Request) -> Response:
        response = RedirectResponse("/", status_code=303)
        sign_out(store, response, current_session(store, request))
        return response

    @router.get("/api/cameras")
    def cameras(session: SignedIn, images: Images, response: Response) -> dict:
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        pictures: dict[str, list[int]] = {}
        for camera, taken_ms in images.list_pictures(account_id):
            pictures.setdefault(camera, []).append(taken_ms)
        places, limits = Places(store, account_id, pictures), limits_for(session.account)
        full = len(places.routes) >= limits.routes
        off = {c for c in places.cameras if any(choice.off for choice in choices_about(c, places.choices))}
        return {
            "account": session.account.account_identifier,
            "refused": bool(session.account.refused_at),  # Ring no longer lets ClearPath in
            "cameras": [
                {
                    "id": camera,
                    "name": places.camera(camera),
                    "named": places.is_named(camera),
                    "off": camera in off,
                    # Whether pictures are being saved. If not, the resident can choose it.
                    "chosen": is_chosen(camera, places.choices, bool(places.on(camera)), time.time()),
                    "pictures": sorted(pictures.get(camera, []), reverse=True)[:MAX_PICTURES],
                    "routes": [
                        {
                            **_route(r, store.get_watch(account_id, camera, r.route_id), pictures.get(camera, [])),
                            "where": places.where(camera, r.route_id),  # "" when there is only one route
                        }
                        for r in places.on(camera)
                    ],
                    "can_add_route": not full and len(places.on(camera)) < limits.routes_per_camera,
                }
                for camera in listed(places)
            ],
        }

    def listed(places: Places) -> list[str]:
        """A device with several lenses can be chosen before it's known which ones it has. Once
        pictures or movement show them, the lenses are listed instead of the device."""
        parts = {device_of(c) for c in places.cameras if "/" in c}
        return [c for c in places.cameras if c not in parts or places.on(c)]

    def ring_cameras(account_id: str) -> dict[str, dict]:
        """By camera id: the name in the Ring app, and how the camera is doing now."""
        if is_sample(account_id):
            return sample.cameras()
        try:
            devices = ask_ring(store, ring, account_id, ring.list_devices)
        except RelinkRequired:
            raise HTTPException(409, t("Ring no longer lets ClearPath in. Please connect ClearPath again in the Ring app.")) from None
        except (RingError, httpx.HTTPError, TimeoutError) as exc:
            log.warning("no list of cameras from Ring", extra={"account_id": account_id, "reason": str(exc)})
            raise HTTPException(502, t("Ring didn't answer. Please try again in a few minutes.")) from None
        return {
            camera_id(str(d["id"])): {
                "name": clean_name(str(d["name"] or "")) or "",
                "online": d["online"] if isinstance(d["online"], bool) else None,  # None: Ring didn't say
                "encrypted": d["e2e_encrypted"] is True,
                "motion_off": d["motion_off"],
            }
            for d in devices
            if d["has_camera"]
        }

    @router.get("/api/cameras/ring")
    def cameras_at_ring(session: SignedIn, response: Response) -> dict:
        """`listed` says which are in /api/cameras too, maybe as one entry for each lens. No picture is
        taken or fetched."""
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        known = {device_of(c) for c in Places(store, account_id).cameras}
        found = ring_cameras(account_id)
        return {
            "cameras": [
                {**about, "id": c, "name": about["name"] or t("Camera"), "listed": c in known} for c, about in found.items()
            ]
        }

    @router.post("/api/camera", dependencies=[Depends(require_json)])
    def change_camera(session: SignedIn, images: Images, body: CameraInput) -> dict:
        account_id, camera = session.account.account_id, _check_camera(body.camera)
        suggested = ""  # what it's called in the Ring app
        if body.use:
            places = all_places(images, account_id)
            known, choice = camera in places.cameras, places.choices.get(camera)
            if not known or not choice or not choice.name:
                try:
                    at_ring = ring_cameras(account_id)
                    known = known or camera in at_ring
                    suggested = at_ring[camera]["name"] if camera in at_ring else ""
                except HTTPException:
                    if not known:
                        raise
            if not known:
                raise HTTPException(404, t("Camera not found."))
        with editing(store, account_id):
            places = all_places(images, account_id)
            if camera not in places.cameras and not body.use:
                raise HTTPException(404, t("Camera not found."))
            taken = {places.camera(c) for c in places.cameras if c != camera}
            choice = places.choices.get(camera)
            if choice is None or not choice.name:
                name = suggested or (places.stored_camera(camera) if camera in places.cameras else "")
                choice = replace(choice or Camera(account_id, camera), name="" if name in taken else name)
            was_off = any(c.off for c in choices_about(camera, places.choices))
            if body.name is not None:
                name = _check_name(body.name)
                if name in taken:
                    raise HTTPException(409, t("Another camera already has this name."))
                choice = replace(choice, name=name)
            if body.use or body.off is False:
                choice = replace(choice, off=False, allowed_until=int(time.time()) + PREVIEW_SECONDS)
            elif body.off:
                choice = replace(choice, off=True, allowed_until=0)
            if choice.off != was_off:
                choice = replace(choice, revision=choice.revision + 1)
            store.put_camera(choice)  # first, so the worker saves nothing new while the rest is deleted
            device = places.choices.get(device_of(camera))
            if not choice.off and device and device.off and device.camera != camera:
                store.put_camera(replace(device, off=False, revision=device.revision + 1))
            if body.off:
                forget_camera(store, images, places, camera)
        still_linked(account_id, images)
        log.info("camera changed", extra={"account_id": account_id, "camera": camera, "off": choice.off, "use": body.use})
        return {"id": camera, "name": shown(choice.name), "off": choice.off}

    def jpeg(content: bytes | None) -> Response:
        if content is None:
            raise HTTPException(404, t("This picture is no longer available."))
        return Response(content, media_type="image/jpeg", headers=PRIVATE)

    @router.get("/api/picture")
    def picture(session: SignedIn, images: Images, camera: str, taken_ms: int) -> Response:
        return jpeg(images.get_picture(session.account.account_id, _check_camera(camera), taken_ms))

    @router.get("/api/reference")
    def reference(session: SignedIn, images: Images, camera: str, taken_ms: int) -> Response:
        return jpeg(images.get_reference(session.account.account_id, _check_camera(camera), taken_ms))

    @router.get("/api/route/new-view")
    def new_view(
        session: SignedIn, images: Images, response: Response, camera: str, route: str = FIRST_ROUTE, taken_ms: int | None = None
    ) -> dict:
        """Without `taken_ms`, ClearPath also picks the picture. Changes nothing: the resident looks
        at it and saves it as any other route. `points` is null when ClearPath can't tell."""
        response.headers.update(PRIVATE)
        account_id = session.account.account_id
        limiter.check(NEW_VIEW, account_id)
        try:
            with held(store, account_id, NEW_VIEW_LOCK, seconds=30):
                return look_for_route(images, account_id, camera, route, taken_ms)
        except Busy:
            raise HTTPException(429, t("ClearPath is still looking. Please wait a moment."), {"Retry-After": "10"}) from None

    def look_for_route(images: ImageStore, account_id: str, camera: str, route: str, taken_ms: int | None) -> dict:
        current = find_route(account_id, WhichRoute(camera=camera, route=route))
        approved = images.get_reference(account_id, camera, current.taken_ms)
        found = None
        try:
            if approved and taken_ms is not None:
                content = images.get_picture(account_id, camera, taken_ms)
                points = where_now(Scene(approved), content, current.points) if content else None
                found = (taken_ms, points) if points else None
            elif approved:
                watch = store.get_watch(account_id, camera, route)
                # Pictures up to the last one that could be compared still show the old view.
                since = max(current.taken_ms, watch.checked_ms if watch and watch.route_version == current.version else 0)
                times = sorted((ms for c, ms in images.list_pictures(account_id) if c == camera and ms > since), reverse=True)
                found = suggest(approved, current.points, times, lambda ms: images.get_picture(account_id, camera, ms))
        except UnreadablePicture as exc:
            log.warning("route not found in the new view: a picture can't be read", extra={"camera": camera, "reason": str(exc)})
        if found and route_problem(found[1]):
            found = None
        log.info("looked for the route in a new view", extra={"account_id": account_id, "camera": camera, "found": bool(found)})
        return {"taken_ms": found[0], "points": found[1]} if found else {"taken_ms": taken_ms, "points": None}

    @router.put("/api/route", dependencies=[Depends(require_json)])
    def save_route(session: SignedIn, images: Images, body: RouteInput) -> dict:
        with editing(store, session.account.account_id):
            account_id, camera = session.account.account_id, _check_camera(body.camera)
            if not body.approved:
                raise HTTPException(422, t("Please confirm that the route is clear in this picture."))
            points = [(round(x, 4), round(y, 4)) for x, y in body.points]
            if problem := route_problem(points):
                raise HTTPException(422, problem)

            name = _check_name(body.name) if body.name is not None else None
            places, now = all_places(images, account_id), int(time.time())
            choice = places.choices.get(camera)
            if choice and choice.off:
                raise HTTPException(409, t("This camera is turned off in ClearPath. Turn it on first."))
            others = places.on(camera)
            current = next((r for r in others if r.route_id == body.route), None)
            if body.version and (current is None or body.version != current.version):
                raise HTTPException(409, t(CHANGED))
            if current is None:
                limits = limits_for(session.account)
                if body.route not in (NEW_ROUTE, FIRST_ROUTE):
                    raise HTTPException(404, t("This route isn't there any more. Reload the page to see your routes."))
                if len(others) >= limits.routes_per_camera or len(places.routes) >= limits.routes:
                    raise HTTPException(409, t("You've reached the number of routes ClearPath can watch. Remove one first."))
                route_id = secrets.token_hex(4) if body.route == NEW_ROUTE else FIRST_ROUTE
                current = WalkingRoute(
                    account_id, camera, body.taken_ms, points, now, [], route_id, places.new_route(camera), int(time.time() * 1000)
                )
            others = [r for r in others if r.route_id != current.route_id]
            if name and any(shown(r.name or DEFAULT_ROUTE) == name for r in others):
                raise HTTPException(409, t("Another route on this camera already has this name."))

            keep_reference(images, account_id, camera, body.taken_ms)
            # The other approved pictures show the same view, so they stay while only the drawing changes.
            also_clear = current.also_clear if current.taken_ms == body.taken_ms else []
            route = replace(
                current,
                taken_ms=body.taken_ms,
                points=points,
                updated_at=now,
                also_clear=also_clear,
                name=name or current.name,
                first_saved_at=current.first_saved_at or current.updated_at,
            )
            put_route(images, route)
            for used in {camera, *(r.camera for r in places.routes)}:
                # From here on "Camera 1" stays the same camera, whichever others are added.
                kept = places.choices.get(used) or Camera(account_id, used)
                if not kept.name:
                    store.put_camera(replace(kept, name=places.stored_camera(used)))
            log.info("walking route saved", extra={"account_id": account_id, "camera": camera, "corners": len(points)})
            return _route(route, None)

    @router.post("/api/route/name", dependencies=[Depends(require_json)])
    def name_route(session: SignedIn, images: Images, body: RouteNameInput) -> dict:
        with editing(store, session.account.account_id):
            account_id = session.account.account_id
            route, name = find_route(account_id, body), _check_name(body.name)
            others = [r for r in store.list_routes(account_id) if r.camera == route.camera and r.key != route.key]
            if any(shown(r.name or DEFAULT_ROUTE) == name for r in others):
                raise HTTPException(409, t("Another route on this camera already has this name."))
            route = replace(route, name=name)
            store.put_route(route)
            still_linked(account_id, images)
            return _route(route, store.get_watch(account_id, route.camera, route.route_id))

    @router.post("/api/route/remove", dependencies=[Depends(require_json)])
    def remove_route(session: SignedIn, images: Images, body: WhichRoute) -> dict:
        with editing(store, session.account.account_id):
            account_id = session.account.account_id
            route = find_route(account_id, body)
            forget_route(store, route, int(time.time() * 1000))
            drop_references(images, account_id, route.camera, {route.taken_ms, *route.also_clear})
            log.info("walking route removed", extra={"account_id": account_id, "camera": route.camera})
            return {"status": "removed"}

    @router.post("/api/clear", dependencies=[Depends(require_json)])
    def add_clear(session: SignedIn, images: Images, body: ClearInput) -> dict:
        """The floor can look very different when a door opens or a lamp is on. The resident
        shows ClearPath that it's still clear, and what it had found is forgotten."""
        with editing(store, session.account.account_id):
            account_id, camera = session.account.account_id, _check_camera(body.camera)
            if not body.approved:
                raise HTTPException(422, t("Please confirm that nothing is in the way in this picture."))
            route = find_route(account_id, body)
            keep_reference(images, account_id, camera, body.taken_ms)
            others = [ms for ms in route.also_clear if ms != body.taken_ms]
            if body.taken_ms != route.taken_ms:
                others = [*others, body.taken_ms][-MAX_ALSO_CLEAR:]
            route = replace(route, also_clear=others, updated_at=int(time.time()), first_saved_at=route.first_saved_at or route.updated_at)
            put_route(images, route, dismissed_ms=body.taken_ms)
            log.info("another clear picture approved", extra={"account_id": account_id, "camera": camera})
            return _route(route, None)

    @router.post("/api/clear/remove", dependencies=[Depends(require_json)])
    def not_clear(session: SignedIn, images: Images, body: PictureInput) -> dict:
        """Undo also_clear, for a picture approved by mistake."""
        with editing(store, session.account.account_id):
            account_id, camera = session.account.account_id, _check_camera(body.camera)
            route = find_route(account_id, body)
            if body.taken_ms not in route.also_clear:
                raise HTTPException(404, t("This picture was already removed."))
            others = [ms for ms in route.also_clear if ms != body.taken_ms]
            route = replace(route, also_clear=others, updated_at=int(time.time()), first_saved_at=route.first_saved_at or route.updated_at)
            put_route(images, route)
            log.info("clear picture removed", extra={"account_id": account_id, "camera": camera})
            return _route(route, None)

    return router
