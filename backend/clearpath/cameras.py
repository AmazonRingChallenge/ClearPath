"""Which cameras ClearPath may save pictures from: only those the resident chose.

Ring tells us about motion on every camera of the account. A camera counts as chosen when

  a walking route is marked on it, or
  the resident pressed "Use this camera" in the last PREVIEW_DAYS days, so there are pictures to
  mark a route on. Without a route by then, saving stops until it's chosen again.

and the resident hasn't turned it off. Motion on any other camera only leaves its id in the list
on /routes, and no picture is fetched.

A choice about a device covers each of its lenses. The answer is asked for again after a picture
is saved, and `revision` tells whether the camera was turned off and on in between.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .store import Camera, Store

PREVIEW_DAYS = 7
PREVIEW_SECONDS = PREVIEW_DAYS * 24 * 60 * 60


@dataclass(frozen=True)
class Permission:
    """Two of these are the same only if nothing was turned off or connected again in between."""

    installed_at: int
    revisions: tuple[int, ...]


def device_of(camera: str) -> str:
    return camera.partition("/")[0]


def choices_about(camera: str, choices: dict[str, Camera]) -> list[Camera]:
    return [c for name in dict.fromkeys((camera, device_of(camera))) if (c := choices.get(name))]


def is_chosen(camera: str, choices: dict[str, Camera], routed: bool, now: float) -> bool:
    about = choices_about(camera, choices)
    if any(c.off for c in about):
        return False
    return routed or any(c.allowed_until > now for c in about)


def permission(store: Store, account_id: str, camera: str, now: float | None = None) -> Permission | None:
    """None if pictures from this camera may not be saved."""
    link = store.get_linked(account_id)
    if link is None:
        return None
    names = dict.fromkeys((camera, device_of(camera)))
    choices = {name: c for name in names if (c := store.get_camera(account_id, name))}
    routed = any(r.camera == camera for r in store.list_routes(account_id))
    if not is_chosen(camera, choices, routed, time.time() if now is None else now):
        return None
    return Permission(link.installed_at, tuple(choices[n].revision if n in choices else 0 for n in names))


def is_off(store: Store, account_id: str, camera: str) -> bool:
    return any(c.off for n in {camera, device_of(camera)} if (c := store.get_camera(account_id, n)))
