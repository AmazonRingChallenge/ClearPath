"""What cameras and routes are called, so people know which one is meant.

    Places(store, account_id).where(camera, route_id)

gives "Hallway", "Bed to bathroom" or "Hallway, Bed to bathroom": only as much as it takes to
tell routes apart, and nothing when there is only one. Names are typed by the resident and
checked with family.clean_name, so they are safe to put in emails (as text, never as HTML).
"""

from __future__ import annotations

from collections.abc import Iterable

from .store import Store, WalkingRoute

DEFAULT_ROUTE = "Walking route"


def _unused(word: str, taken: set[str], start: int = 1) -> str:
    n = start
    while f"{word} {n}" in taken:
        n += 1
    return f"{word} {n}"


class Places:
    def __init__(self, store: Store, account_id: str, seen: Iterable[str] = ()) -> None:
        """`seen` adds cameras that have no route yet."""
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
        return self._names.get(camera, "Another camera")

    def route(self, camera: str, route_id: str) -> str | None:
        """None if the route was removed."""
        return next((r.name or DEFAULT_ROUTE for r in self.on(camera) if r.route_id == route_id), None)

    def new_route(self, camera: str) -> str:
        """What to call the next route on a camera, if the resident doesn't say."""
        taken = {r.name or DEFAULT_ROUTE for r in self.on(camera)}
        return _unused("Route", taken, start=2) if taken else DEFAULT_ROUTE

    def where(self, camera: str, route_id: str) -> str:
        parts = []
        if len({r.camera for r in self.routes} | {camera}) > 1:
            parts.append(self.camera(camera))
        if len(self.on(camera)) > 1 and (name := self.route(camera, route_id)):
            parts.append(name)
        return ", ".join(parts)


def forget_route(store: Store, route: WalkingRoute, now_ms: int) -> None:
    """Remove a route and what was being watched on it. What was flagged stays in the history."""
    store.remove_route(route.account_id, route.camera, route.route_id)
    for finding in store.list_findings(route.account_id):
        if (finding.camera, finding.route_id) == (route.camera, route.route_id) and not finding.ended_ms:
            store.end_finding(route.account_id, finding.id, now_ms, "removed")
