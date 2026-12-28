"""Deciding what counts as an obstruction: something new on the route that stays put.

Pictures only arrive when the camera sees motion, seconds or hours apart, and whoever set
it off is often in them. So time alone says nothing. Something becomes a possible
obstruction when the same spot looks the same in MIN_SIGHTINGS pictures that span at least
MIN_SPAN_MS. Someone passing by looks different in each one.

For each new picture, everything we're already watching is one of these:

  still there  the spot looks as it did when last seen
  gone         the spot looks like an approved picture again
  covered      neither, usually because someone is in front of it; leave it as it was
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np

from .detection import GRID, Comparison, Picture, UnreadablePicture, align, box, compare, route_mask, same_thing
from .images import ImageStore
from .learning import apply_lessons, corrected_name, is_wary
from .places import forget_route
from .store import Finding, Lesson, RouteWatch, Store, WalkingRoute, WatchedThing

if TYPE_CHECKING:
    from .naming import Look, ObjectNamer

log = logging.getLogger(__name__)

MIN_SIGHTINGS = 3
MIN_SPAN_MS = 10 * 60 * 1000
# Where the resident has said more than once that nothing was there (learning.is_wary).
WARY_SIGHTINGS = 6
WARY_SPAN_MS = 60 * 60 * 1000
# Pictures closer together than this are one look: someone can stand still for a few seconds.
MIN_GAP_MS = 60 * 1000
MAX_COVERED = 5  # then forget it, unless it was already a possible obstruction
MAX_THINGS = 8
OVERLAP = 0.5  # share of the smaller of two spots that makes them the same spot
MAX_LOOKS = 3  # pictures to try to name a thing from
CLEAR = 0.2  # share of a spot that may still look new when the thing is gone


def _pack(mask: np.ndarray) -> str:
    return base64.b64encode(np.packbits(mask).tobytes()).decode()


def _unpack(text: str) -> np.ndarray:
    bits = np.unpackbits(np.frombuffer(base64.b64decode(text), dtype=np.uint8), count=GRID[0] * GRID[1])
    return bits.reshape(GRID).astype(bool)


def _covers(changed: np.ndarray, mask: np.ndarray) -> float:
    return float((changed & mask).sum() / mask.sum())


def _same_spot(a: np.ndarray, b: np.ndarray) -> bool:
    return bool((a & b).sum() >= OVERLAP * min(a.sum(), b.sum()))


def _is_obstruction(thing: WatchedThing, wary: bool) -> bool:
    sightings, span_ms = (WARY_SIGHTINGS, WARY_SPAN_MS) if wary else (MIN_SIGHTINGS, MIN_SPAN_MS)
    return thing.sightings >= sightings and thing.seen_ms - thing.first_ms >= span_ms


def _finding(watch: RouteWatch, thing: WatchedThing) -> Finding:
    return Finding(
        account_id=watch.account_id,
        id=watch.finding_id(thing),
        camera=watch.camera,
        first_ms=thing.first_ms,
        flagged_ms=thing.flagged_ms,
        seen_ms=thing.seen_ms,
        box=thing.box,
        route_id=watch.route_id,
        name=thing.name,
        look=thing.look,
    )


class ObstructionFinder:
    def __init__(self, store: Store, images: ImageStore, namer: Callable[[], ObjectNamer] | None = None) -> None:
        self.store = store
        self.images = images
        self.namer = namer  # called when there is something to name; None leaves everything unnamed

    def check(self, account_id: str, camera: str, taken_ms: int, content: bytes) -> list[RouteWatch]:
        """Compare a new picture with the approved ones of every route on this camera, and remember
        what's new. One entry for each route the picture was used for."""
        ids = {"account_id": account_id, "camera": camera, "taken_ms": taken_ms}
        routes = [r for r in self.store.list_routes(account_id) if r.camera == camera]
        if not routes:
            return []
        try:
            picture = Picture(content)
        except UnreadablePicture as exc:
            log.warning("route not checked: a picture can't be read", extra={**ids, "reason": str(exc)})
            return []
        watches = []
        for route in routes:
            try:
                watch = self._check_route(route, picture, taken_ms, content)
            except Exception:
                # One route's trouble must not keep the others from being checked.
                log.exception("route check failed", extra={**ids, "route": route.route_id})
                continue
            if watch:
                watches.append(watch)
        return watches

    def _check_route(self, route: WalkingRoute, picture: Picture, taken_ms: int, content: bytes) -> RouteWatch | None:
        account_id, camera, route_id = route.account_id, route.camera, route.route_id
        ids = {"account_id": account_id, "camera": camera, "route": route_id, "taken_ms": taken_ms}
        try:
            result = self._compare(route, picture)
        except UnreadablePicture as exc:
            log.warning("route not checked: a picture can't be read", extra={**ids, "reason": str(exc)})
            return None
        if result is None:
            log.error("route not checked: the approved picture is missing", extra=ids)
            return None

        looks: dict[str, Look] = {}
        for _ in range(5):  # two pictures can be processed at the same time
            old = self.store.get_watch(account_id, camera, route_id)
            version = old.version if old else 0
            if old is None or old.route_version != route.version:
                old = RouteWatch(account_id, camera, route.version, last_ms=route.taken_ms, route_id=route_id)
            if taken_ms <= old.last_ms:
                # Ring returned the same picture for two events, or this one arrived late.
                log.info("route not checked: a newer picture was already used", extra=ids)
                return None
            lessons = self.store.list_lessons(account_id)
            new = self._update(old, result, picture, taken_ms, lessons)
            self._name(new, content, lessons, looks)
            if quieted := apply_lessons(new, lessons):
                log.info("kept quiet: the resident said so before", extra={**ids, "things": len(quieted)})
            new.version = version + 1
            if self.store.put_watch(new, expected_version=version):
                break
        else:
            log.warning("route not checked: too many pictures at once", extra=ids)
            return None

        self._keep_history(new)
        if self.store.get_linked(account_id) is None:
            # The resident removed ClearPath while this was running. Keep nothing.
            self.store.delete_account(account_id)
            return None
        if not any(r.key == route.key for r in self.store.list_routes(account_id)):
            # The resident removed the route while this was running.
            forget_route(self.store, route, taken_ms)
            return None
        log.info(
            "route checked",
            extra={
                **ids,
                "problem": result.problem,
                "new_in_picture": len(result.objects or []),
                "watching": sum(not t.flagged_ms and not t.quiet for t in new.things),
                "possible_obstructions": sum(bool(t.flagged_ms) for t in new.things),
            },
        )
        return new

    def _name(self, watch: RouteWatch, content: bytes, lessons: list[Lesson], looks: dict[str, Look]) -> None:
        """Name the possible obstructions this picture shows. `looks` remembers what was found,
        because saving may need another try and this takes a second or two."""
        if self.namer is None:
            return
        for thing in watch.things:
            if not thing.flagged_ms or thing.seen_ms != watch.last_ms or thing.looks >= MAX_LOOKS:
                continue
            if thing.name and thing.look:
                continue
            try:
                look = looks.get(thing.mask) or self.namer().look(content, thing.box)
            except Exception:
                # The name is an extra. What was found still counts.
                log.exception("not named", extra={"account_id": watch.account_id})
                return
            looks[thing.mask] = look
            thing.looks += 1
            thing.look = thing.look or look.vector
            known, name = corrected_name(look.vector, lessons)
            thing.name = name if known else look.name
            if known:
                thing.looks = MAX_LOOKS
            log.info("named", extra={"account_id": watch.account_id, "thing": thing.name, "try": thing.looks})

    def _keep_history(self, watch: RouteWatch) -> None:
        """Save the possible obstructions there are now, and end the saved ones that are gone.
        Works from the full list each time, so the next picture repairs anything missed."""
        current = [_finding(watch, t) for t in watch.things if t.flagged_ms]
        for finding in current:
            self.store.put_finding(finding)
        ids = {f.id for f in current}
        for finding in self.store.list_findings(watch.account_id):
            same_route = (finding.camera, finding.route_id) == (watch.camera, watch.route_id)
            if same_route and not finding.ended_ms and finding.id not in ids:
                self.store.end_finding(watch.account_id, finding.id, watch.last_ms, "cleared")

    def _compare(self, route: WalkingRoute, picture: Picture) -> Comparison | None:
        """Compare with every approved picture. Something is new only if none of them explains it."""
        content = self.images.get_reference(route.account_id, route.camera, route.taken_ms)
        if content is None:
            return None
        first, mask = Picture(content), route_mask(route.points)
        results = [compare(first, picture, mask)]
        for taken_ms in route.also_clear:
            content = self.images.get_reference(route.account_id, route.camera, taken_ms)
            if content is not None:
                results.append(compare(align(first, Picture(content), mask), picture, mask))
        usable = [r for r in results if r.problem is None]
        if not usable:
            return results[0]
        best = min(usable, key=lambda r: int(r.changed.sum()))
        changed = np.logical_and.reduce([r.changed for r in usable])
        objects = [o for o in best.objects if all(_covers(r.changed, o) >= CLEAR for r in usable)]
        return Comparison(None, best.shift, changed, objects)

    def _update(
        self, old: RouteWatch, result: Comparison, picture: Picture, taken_ms: int, lessons: list[Lesson]
    ) -> RouteWatch:
        if result.problem:
            again = old.problem == result.problem
            return replace(
                old,
                last_ms=taken_ms,
                problem=result.problem,
                problem_count=old.problem_count + 1 if again else 1,
                problem_since_ms=(old.problem_since_ms if again else 0) or taken_ms,
            )

        earlier: dict[int, Picture | None] = {}
        things: list[WatchedThing] = []
        for thing in old.things:
            mask = _unpack(thing.mask)
            if thing.seen_ms not in earlier:
                content = self.images.get_picture(old.account_id, old.camera, thing.seen_ms)
                earlier[thing.seen_ms] = Picture(content) if content else None
            before = earlier[thing.seen_ms]
            if before is None:
                # Its picture has been deleted by the 7-day rule, so go by the spot alone.
                still_there = any(_same_spot(mask, o) for o in result.objects)
            else:
                still_there = same_thing(before, thing.shift, picture, result.shift, mask)

            if still_there:
                separate = taken_ms - thing.counted_ms >= MIN_GAP_MS
                thing = replace(
                    thing,
                    seen_ms=taken_ms,
                    counted_ms=taken_ms if separate else thing.counted_ms,
                    sightings=thing.sightings + separate,
                    covered=0,
                    shift=result.shift,
                    box=box(mask, result.shift),
                )
                wary = is_wary(lessons, old.camera, thing.box, taken_ms)
                if not thing.flagged_ms and not thing.quiet and _is_obstruction(thing, wary):
                    thing.flagged_ms = taken_ms
                    log.info(
                        "possible obstruction found",
                        extra={"account_id": old.account_id, "camera": old.camera, "since_ms": thing.first_ms},
                    )
            elif _covers(result.changed, mask) < CLEAR:
                if thing.flagged_ms:
                    log.info("possible obstruction gone", extra={"account_id": old.account_id, "camera": old.camera})
                continue
            else:
                thing = replace(thing, covered=thing.covered + 1)
                if not thing.flagged_ms and thing.covered >= MAX_COVERED:
                    continue
            things.append(thing)

        # Skip what we just saw again, and anything in front of a possible obstruction.
        known = [_unpack(t.mask) for t in things if t.flagged_ms or t.seen_ms == taken_ms]
        for mask in result.objects:
            if not any(_same_spot(mask, k) for k in known):
                things.append(
                    WatchedThing(
                        mask=_pack(mask),
                        first_ms=taken_ms,
                        seen_ms=taken_ms,
                        counted_ms=taken_ms,
                        shift=result.shift,
                        box=box(mask, result.shift),
                    )
                )
        # If there are too many, keep the possible obstructions and the newest of the rest.
        things.sort(key=lambda t: (bool(t.flagged_ms), t.seen_ms, t.sightings), reverse=True)
        return replace(
            old,
            last_ms=taken_ms,
            checked_ms=taken_ms,
            problem=None,
            problem_count=0,
            problem_since_ms=0,
            things=things[:MAX_THINGS],
        )
