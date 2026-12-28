"""What cameras and routes are called, so people know which one is meant.

    Places(store, account_id).where(camera, route_id)

gives "Hallway", "Bed to bathroom" or "Hallway, Bed to bathroom": only as much as it takes to
tell routes apart, and nothing when there is only one. Names are typed by the resident and
checked with family.clean_name, so they are safe to put in emails (as text, never as HTML).
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable

from .i18n import later, t
from .images import ImageStore
from .store import Store, WalkingRoute

DEFAULT_ROUTE = later("Walking route")
_NUMBERED = {"Camera": later("Camera {number}"), "Route": later("Route {number}")}


def shown(name: str) -> str:
    """The names we make up are stored in English, so everyone in the family sees them in their own
    language. Names that the resident typed stay as they are."""
    if name == DEFAULT_ROUTE:
        return t(DEFAULT_ROUTE)
    numbered = re.fullmatch(r"(Camera|Route) (\d+)", name)
    return t(_NUMBERED[numbered[1]], number=numbered[2]) if numbered else name


def _unused(word: str, taken: set[str], start: int = 1) -> str:
    n = start
    taken = taken | {shown(name) for name in taken}
    while {f"{word} {n}", shown(f"{word} {n}")} & taken:
        n += 1
    return f"{word} {n}"


class Places:
    def __init__(self, store: Store, account_id: str, seen: Iterable[str] = ()) -> None:
        """`seen` adds cameras that have no route yet."""
        self.account_id = account_id
        self.routes = store.list_routes(account_id)
        self.choices = {c.camera: c for c in store.list_cameras(account_id)}
        self._names = {c.camera: c.name for c in self.choices.values() if c.name}
        # Cameras with a route come first, so a new camera doesn't change what the others are called.
        used = [r.camera for r in self.routes]
        self.cameras = list(dict.fromkeys([*used, *sorted({*seen, *self.choices})]))
        for camera in self.cameras:
            if camera not in self._names:
                self._names[camera] = _unused("Camera", set(self._names.values()))

    def on(self, camera: str) -> list[WalkingRoute]:
        return [r for r in self.routes if r.camera == camera]

    def camera(self, camera: str) -> str:
        return shown(self.stored_camera(camera)) if camera in self._names else t("Another camera")

    def stored_camera(self, camera: str) -> str:
        return self._names[camera]

    def is_named(self, camera: str) -> bool:
        """By the resident. "Camera 1" is only what we call it until then, also once it's stored."""
        return re.fullmatch(r"Camera \d+", self.stored_camera(camera)) is None

    def route(self, camera: str, route_id: str) -> str | None:
        """None if the route was removed."""
        return next((shown(r.name or DEFAULT_ROUTE) for r in self.on(camera) if r.route_id == route_id), None)

    def new_route(self, camera: str) -> str:
        """What to call the next route on a camera, if the resident doesn't say. For storing, not showing."""
        taken = {r.name or DEFAULT_ROUTE for r in self.on(camera)}
        return _unused("Route", taken, start=2) if taken else DEFAULT_ROUTE

    def where(self, camera: str, route_id: str) -> str:
        parts = []
        if len({r.camera for r in self.routes} | {camera}) > 1:
            parts.append(self.camera(camera))
        if len(self.on(camera)) > 1 and (name := self.route(camera, route_id)):
            parts.append(name)
        return ", ".join(parts)


def end_findings(store: Store, route: WalkingRoute, now_ms: int, how: str, only: set[str] | None = None) -> None:
    """End what is still open on a route. `only` limits it to some findings."""
    for finding in store.list_findings(route.account_id):
        same_route = (finding.camera, finding.route_id) == (route.camera, route.route_id)
        if same_route and not finding.ended_ms and (only is None or finding.id in only):
            store.end_finding(route.account_id, finding.id, now_ms, how)


def forget_route(store: Store, route: WalkingRoute, now_ms: int) -> None:
    """Remove a route and what was being watched on it. What was flagged stays in the history."""
    store.remove_route(route.account_id, route.camera, route.route_id)
    end_findings(store, route, now_ms, "removed")


def forget_camera(store: Store, images: ImageStore, places: Places, camera: str) -> None:
    """Everything about a camera but the choice to use it: routes, pictures, and who it was shared with."""
    now_ms = int(time.time() * 1000)
    for route in places.on(camera):
        forget_route(store, route, now_ms)
    # If it's turned on again later, sharing it is a new decision.
    for member in store.list_members(places.account_id):
        if camera in member.cameras:
            others = [c for c in member.cameras if c != camera]
            store.update_member(places.account_id, member.member_id, cameras=others)
    images.delete_camera(places.account_id, camera)
