"""The page where the resident approves a clear picture and draws the walking route.

  GET  /routes          the page
  POST /sign-out
  GET  /api/cameras     each camera's saved pictures and its route, if it has one
  GET  /api/picture     one saved picture
  GET  /api/reference   the approved picture for a camera's route
  PUT  /api/route       approve a picture and save the route drawn on it
  POST /api/clear       approve another picture of the same route, taken in different light
  POST /api/clear/remove    take that back

Pictures show the inside of a home. Every request here needs a session, and the
account always comes from that session, never from the browser's input. Pictures
pass through this API, so there are no S3 links that would work for anyone else.
"""

import logging
import re
import time
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from .images import ImageStore
from .pages import NAV, PRIVATE, load, render, signed_out
from .sessions import Session, current_session, renew, session_required, sign_out
from .store import RouteWatch, Store, WalkingRoute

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

Point = tuple[float, float]


class RouteInput(BaseModel):
    camera: str = Field(max_length=500)
    taken_ms: int = Field(gt=0)
    # Corners as shares of the picture's width and height, so the size doesn't matter.
    points: list[Point] = Field(min_length=MIN_CORNERS, max_length=MAX_CORNERS)
    # The resident ticked "the route is clear in this picture".
    approved: bool


class PictureInput(BaseModel):
    camera: str = Field(max_length=500)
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
        return "Keep every corner inside the picture."
    if any(y < TOP_BAND for _, y in points):
        return "Keep the route below the shaded strip at the top of the picture."
    n = len(points)
    edges = [(points[i], points[(i + 1) % n]) for i in range(n)]
    if any(_cross(*edges[i], *edges[j]) for i in range(n) for j in range(i + 1, n)):
        return "The edges of the route cross each other. Move the corners so they don't."
    area = abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in edges)) / 2
    if area < MIN_AREA:
        return "The route is too small. Move the corners apart so it covers the floor people walk on."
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
            {"box": t.box, "first_ms": t.first_ms, "seen_ms": t.seen_ms, "sightings": t.sightings} for t in flagged
        ],
        "watching": len(watch.things) - len(flagged),
    }


def _route(route: WalkingRoute, watch: RouteWatch | None) -> dict:
    return {
        "taken_ms": route.taken_ms,
        "points": route.points,
        "also_clear": route.also_clear,
        "status": _status(route, watch),
    }


def _check_camera(camera: str) -> str:
    if not _CAMERA.fullmatch(camera):
        raise HTTPException(404, "Camera not found.")
    return camera


def require_json(request: Request) -> None:
    # Another website can't send this type without permission, which we never give.
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send JSON.")


def create_router(store: Store, images: ImageStore | None) -> APIRouter:
    router = APIRouter()
    page_html = load("routes.html")

    def require_images() -> ImageStore:
        if images is None:
            log.error("CLEARPATH_IMAGES_BUCKET is not set, so pictures can't be shown")
            raise HTTPException(503, "Pictures aren't available right now.")
        return images

    def find_route(account_id: str, camera: str) -> WalkingRoute | None:
        return next((r for r in store.list_routes(account_id) if r.camera == camera), None)

    def keep_reference(images: ImageStore, account_id: str, camera: str, taken_ms: int) -> None:
        # The saved picture is deleted after a few days, so keep a copy of the approved one.
        # When only the drawing changes, the copy is already there and the original may be gone.
        if images.get_reference(account_id, camera, taken_ms) is None:
            content = images.get_picture(account_id, camera, taken_ms)
            if content is None:
                raise HTTPException(404, "This picture is no longer available. Please choose another one.")
            images.put_reference(account_id, camera, taken_ms, content)

    def put_route(images: ImageStore, route: WalkingRoute, dismissed_ms: int | None = None) -> None:
        old = store.put_route(route)
        # ClearPath starts watching afresh, so what it had found ends here.
        now_ms = int(time.time() * 1000)
        for finding in store.list_findings(route.account_id):
            if finding.camera == route.camera and not finding.ended_ms:
                how = "dismissed" if finding.seen_ms == dismissed_ms else "restarted"
                store.end_finding(route.account_id, finding.id, now_ms, how)
        if store.get_linked(route.account_id) is None:
            # The resident removed ClearPath while this was saving. Keep nothing.
            store.delete_account(route.account_id)
            images.delete_account(route.account_id)
            raise HTTPException(401, "Please sign in again.")
        if old:
            for taken_ms in {old.taken_ms, *old.also_clear} - {route.taken_ms, *route.also_clear}:
                images.delete_reference(route.account_id, route.camera, taken_ms)

    SignedIn = Annotated[Session, Depends(session_required(store))]
    Images = Annotated[ImageStore, Depends(require_images)]

    @router.get("/routes", response_class=HTMLResponse)
    def routes_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return signed_out()
        response = render("Walking route", page_html, active="route", nav=NAV, scripts=["routes.js"])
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
        routes = {r.camera: r for r in store.list_routes(account_id)}
        return {
            "account": session.account.account_identifier,
            "cameras": [
                {
                    "id": camera,
                    "pictures": sorted(pictures.get(camera, []), reverse=True),
                    "route": _route(routes[camera], store.get_watch(account_id, camera))
                    if camera in routes
                    else None,
                }
                for camera in sorted(pictures.keys() | routes.keys())
            ],
        }

    def jpeg(content: bytes | None) -> Response:
        if content is None:
            raise HTTPException(404, "This picture is no longer available.")
        return Response(content, media_type="image/jpeg", headers=PRIVATE)

    @router.get("/api/picture")
    def picture(session: SignedIn, images: Images, camera: str, taken_ms: int) -> Response:
        return jpeg(images.get_picture(session.account.account_id, _check_camera(camera), taken_ms))

    @router.get("/api/reference")
    def reference(session: SignedIn, images: Images, camera: str, taken_ms: int) -> Response:
        return jpeg(images.get_reference(session.account.account_id, _check_camera(camera), taken_ms))

    @router.put("/api/route", dependencies=[Depends(require_json)])
    def save_route(session: SignedIn, images: Images, body: RouteInput) -> dict:
        account_id, camera = session.account.account_id, _check_camera(body.camera)
        if not body.approved:
            raise HTTPException(422, "Please confirm that the route is clear in this picture.")
        points = [(round(x, 4), round(y, 4)) for x, y in body.points]
        if problem := route_problem(points):
            raise HTTPException(422, problem)

        keep_reference(images, account_id, camera, body.taken_ms)
        # The other approved pictures show the same view, so they stay while only the drawing changes.
        current = find_route(account_id, camera)
        also_clear = current.also_clear if current and current.taken_ms == body.taken_ms else []
        now = int(time.time())
        first_saved_at = (current.first_saved_at or current.updated_at) if current else now
        route = WalkingRoute(account_id, camera, body.taken_ms, points, now, also_clear, first_saved_at)
        put_route(images, route)
        log.info("walking route saved", extra={"account_id": account_id, "camera": camera, "corners": len(points)})
        return _route(route, None)

    @router.post("/api/clear", dependencies=[Depends(require_json)])
    def add_clear(session: SignedIn, images: Images, body: ClearInput) -> dict:
        """The floor can look very different when a door opens or a lamp is on. The resident
        shows ClearPath that it's still clear, and what it had found is forgotten."""
        account_id, camera = session.account.account_id, _check_camera(body.camera)
        if not body.approved:
            raise HTTPException(422, "Please confirm that nothing is in the way in this picture.")
        route = find_route(account_id, camera)
        if route is None:
            raise HTTPException(404, "Mark a walking route first.")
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
        route = find_route(account_id, camera)
        if route is None or body.taken_ms not in route.also_clear:
            raise HTTPException(404, "This picture was already removed.")
        others = [ms for ms in route.also_clear if ms != body.taken_ms]
        route = replace(route, also_clear=others, updated_at=int(time.time()), first_saved_at=route.first_saved_at or route.updated_at)
        put_route(images, route)
        log.info("clear picture removed", extra={"account_id": account_id, "camera": camera})
        return _route(route, None)

    return router
