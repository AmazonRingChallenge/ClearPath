"""The page where the resident approves a clear picture and draws the walking route.

  GET  /routes          the page
  POST /sign-out
  GET  /api/cameras     each camera's saved pictures and its route, if it has one
  GET  /api/picture     one saved picture
  GET  /api/reference   the approved picture for a camera's route
  PUT  /api/route       approve a picture and save the route drawn on it

Pictures show the inside of a home. Every request here needs a session, and the
account always comes from that session, never from the browser's input. Pictures
pass through this API, so there are no S3 links that would work for anyone else.
"""

import logging
import re
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .images import ImageStore
from .sessions import Session, current_session, renew, sign_out
from .store import Store, WalkingRoute

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
static_files = StaticFiles(directory=STATIC_DIR)

# Ring's watermark covers the top corners of every picture (about 11% of the height).
# routes.js uses the same limit.
TOP_BAND = 0.12
MIN_CORNERS, MAX_CORNERS = 3, 20
MIN_AREA = 0.005  # share of the picture

_CAMERA = re.compile(r"[A-Za-z0-9_.~%-]+(/[A-Za-z0-9_.~%-]+)?")

_PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_PAGE_HEADERS = {
    **_PRIVATE,
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}

Point = tuple[float, float]


class RouteInput(BaseModel):
    camera: str = Field(max_length=500)
    taken_ms: int = Field(gt=0)
    # Corners as shares of the picture's width and height, so the size doesn't matter.
    points: list[Point] = Field(min_length=MIN_CORNERS, max_length=MAX_CORNERS)
    # The resident ticked "the route is clear in this picture".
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


def _check_camera(camera: str) -> str:
    if not _CAMERA.fullmatch(camera):
        raise HTTPException(404, "Camera not found.")
    return camera


def create_router(store: Store, images: ImageStore | None) -> APIRouter:
    router = APIRouter()
    page_html = (STATIC_DIR / "routes.html").read_text(encoding="utf-8")
    signed_out_html = (STATIC_DIR / "signed-out.html").read_text(encoding="utf-8")

    def require_session(request: Request) -> Session:
        session = current_session(store, request)
        if session is None:
            raise HTTPException(401, "Please sign in again.")
        return session

    def require_images() -> ImageStore:
        if images is None:
            log.error("CLEARPATH_IMAGES_BUCKET is not set, so pictures can't be shown")
            raise HTTPException(503, "Pictures aren't available right now.")
        return images

    def require_json(request: Request) -> None:
        # Another website can't send this type without permission, which we never give.
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "Send JSON.")

    SignedIn = Annotated[Session, Depends(require_session)]
    Images = Annotated[ImageStore, Depends(require_images)]

    @router.get("/routes", response_class=HTMLResponse)
    def routes_page(request: Request) -> HTMLResponse:
        session = current_session(store, request)
        if session is None:
            return HTMLResponse(signed_out_html, status_code=401, headers=_PAGE_HEADERS)
        response = HTMLResponse(page_html, headers=_PAGE_HEADERS)
        renew(store, response, session)
        return response

    @router.post("/sign-out")
    def sign_out_route(request: Request) -> Response:
        response = RedirectResponse("/", status_code=303)
        sign_out(store, response, current_session(store, request))
        return response

    @router.get("/api/cameras")
    def cameras(session: SignedIn, images: Images, response: Response) -> dict:
        response.headers.update(_PRIVATE)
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
                    "route": {"taken_ms": routes[camera].taken_ms, "points": routes[camera].points}
                    if camera in routes
                    else None,
                }
                for camera in sorted(pictures.keys() | routes.keys())
            ],
        }

    def jpeg(content: bytes | None) -> Response:
        if content is None:
            raise HTTPException(404, "This picture is no longer available.")
        return Response(content, media_type="image/jpeg", headers=_PRIVATE)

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

        # The saved picture is deleted after a few days, so keep a copy of the approved one.
        # When only the drawing changes, the copy is already there and the original may be gone.
        if images.get_reference(account_id, camera, body.taken_ms) is None:
            content = images.get_picture(account_id, camera, body.taken_ms)
            if content is None:
                raise HTTPException(404, "This picture is no longer available. Please choose another one.")
            images.put_reference(account_id, camera, body.taken_ms, content)
        old = store.put_route(WalkingRoute(account_id, camera, body.taken_ms, points, int(time.time())))

        if store.get_linked(account_id) is None:
            # The resident removed ClearPath while this was saving. Keep nothing.
            store.delete_account(account_id)
            images.delete_account(account_id)
            raise HTTPException(401, "Please sign in again.")
        if old and old.taken_ms != body.taken_ms:
            images.delete_reference(account_id, camera, old.taken_ms)
        log.info("walking route saved", extra={"account_id": account_id, "camera": camera, "corners": len(points)})
        return {"taken_ms": body.taken_ms, "points": points}

    return router
