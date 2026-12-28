"""The page where the resident approves clear pictures and draws walking routes on them.

  GET  /routes          the page
  POST /sign-out
  GET  /api/cameras     each camera's name, saved pictures and routes
  POST /api/camera      rename a camera, or turn it off or on
  GET  /api/picture     one saved picture
  GET  /api/reference   an approved picture
  GET  /api/route/new-view  after the camera moved: a new picture, and where the route is in it
  PUT  /api/route       approve a picture and save the route drawn on it, new or changed
  POST /api/route/name  rename a route
  POST /api/route/remove
  POST /api/clear       approve another picture of the same route, taken in different light
  POST /api/clear/remove    take that back

A request about a route names its camera and `route`, the id from /api/cameras.

Pictures show the inside of a home. Every request here needs a session, and the
account always comes from that session, never from the browser's input. Pictures
pass through this API, so there are no S3 links that would work for anyone else.
"""

import logging
import re
import secrets
import time
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from .family import clean_name
from .i18n import t
from .detection import UnreadablePicture
from .images import ImageStore
from .limits import limits_for
from .new_view import Scene, suggest, where_now
from .pages import NAV, PRIVATE, load, render, signed_out
from .places import DEFAULT_ROUTE, Places, forget_route, shown
from .sessions import Session, current_session, renew, session_required, sign_out
from .store import FIRST_ROUTE, Camera, RouteWatch, Store, WalkingRoute
from .things import phrase

log = logging.getLogger(__name__)

# Ring's watermark covers the top corners of every picture (about 11% of the height).
# routes.js uses the same limit.
TOP_BAND = 0.12
MIN_CORNERS, MAX_CORNERS = 3, 20
MIN_AREA = 0.005  # share of the picture
MAX_ALSO_CLEAR = 4  # approved pictures besides the one the route was drawn on
# One picture can fail to line up because someone is close to the camera.
MOVED_AFTER = 2

_CAMERA = re.compile(r"[A-Za-z0-9_.~%-]+(/[A-Za-z0-9_.~%-]+)?")

NEW_ROUTE = "new"  # instead of a route id, to add one

Point = tuple[float, float]


class WhichRoute(BaseModel):
    camera: str = Field(max_length=500)
    route: str = Field(default=FIRST_ROUTE, max_length=20)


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


def _status(route: WalkingRoute, watch: RouteWatch | None) -> dict | None:
    """What the page shows about a route. None until a picture has been compared with it."""
    if watch is None or watch.route_version != route.version:
        return None
    problem = watch.problem if watch.problem != "moved" or watch.problem_count >= MOVED_AFTER else None
    flagged = [t for t in watch.things if t.flagged_ms]
    return {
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
        "watching": sum(not t.flagged_ms and not t.quiet for t in watch.things),
    }


def _route(route: WalkingRoute, watch: RouteWatch | None) -> dict:
    return {
        "id": route.route_id,
        "name": shown(route.name or DEFAULT_ROUTE),
        "taken_ms": route.taken_ms,
        "points": route.points,
        "also_clear": route.also_clear,
        "status": _status(route, watch),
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


def create_router(store: Store, images: ImageStore | None) -> APIRouter:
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
                return route
        raise HTTPException(404, t("This route isn't there any more. Reload the page to see your routes."))

    def still_linked(account_id: str, images: ImageStore) -> None:
        if store.get_linked(account_id) is None:
            # The resident removed ClearPath while this was saving. Keep nothing.
            store.delete_account(account_id)
            images.delete_account(account_id)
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
        for finding in store.list_findings(route.account_id):
            same_route = (finding.camera, finding.route_id) == (route.camera, route.route_id)
            if same_route and not finding.ended_ms:
                how = "dismissed" if finding.seen_ms == dismissed_ms else "restarted"
                store.end_finding(route.account_id, finding.id, now_ms, how)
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
        response = render(t("Walking route"), load("routes.html"), active="route", nav=NAV, scripts=["routes.js"])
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
        off = {camera for camera, choice in places.choices.items() if choice.off}
        return {
            "account": session.account.account_identifier,
            "cameras": [
                {
                    "id": camera,
                    "name": places.camera(camera),
                    "named": places.is_named(camera),
                    "off": camera in off,
                    "pictures": sorted(pictures.get(camera, []), reverse=True),
                    "routes": [
                        {
                            **_route(r, store.get_watch(account_id, camera, r.route_id)),
                            "where": places.where(camera, r.route_id),  # "" when there is only one route
                        }
                        for r in places.on(camera)
                    ],
                    "can_add_route": not full and len(places.on(camera)) < limits.routes_per_camera,
                }
                for camera in places.cameras
            ],
        }

    @router.post("/api/camera", dependencies=[Depends(require_json)])
    def change_camera(session: SignedIn, images: Images, body: CameraInput) -> dict:
        account_id, camera = session.account.account_id, _check_camera(body.camera)
        places = all_places(images, account_id)
        if camera not in places.cameras:
            raise HTTPException(404, t("Camera not found."))
        choice = places.choices.get(camera) or Camera(account_id, camera, places.stored_camera(camera))
        if body.name is not None:
            name = _check_name(body.name)
            if any(places.camera(c) == name for c in places.cameras if c != camera):
                raise HTTPException(409, t("Another camera already has this name."))
            choice = replace(choice, name=name)
        if body.off is not None:
            choice = replace(choice, off=body.off)
        store.put_camera(choice)  # first, so the worker saves nothing new while the rest is deleted
        if body.off:
            now_ms = int(time.time() * 1000)
            for route in places.on(camera):
                forget_route(store, route, now_ms)
            # If it's turned on again later, sharing it is a new decision.
            for member in store.list_members(account_id):
                if camera in member.cameras:
                    others = [c for c in member.cameras if c != camera]
                    store.update_member(account_id, member.member_id, cameras=others)
            images.delete_camera(account_id, camera)
        still_linked(account_id, images)
        log.info("camera changed", extra={"account_id": account_id, "camera": camera, "off": choice.off})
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
            if used not in places.choices:
                store.put_camera(Camera(account_id, used, places.stored_camera(used)))
        log.info("walking route saved", extra={"account_id": account_id, "camera": camera, "corners": len(points)})
        return _route(route, None)

    @router.post("/api/route/name", dependencies=[Depends(require_json)])
    def name_route(session: SignedIn, images: Images, body: RouteNameInput) -> dict:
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
