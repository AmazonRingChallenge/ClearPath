"""Deciding what counts as an obstruction: something new on the route that stays put.

Pictures only arrive when the camera sees motion, seconds or hours apart, and whoever set
it off is often in them. So time alone says nothing. Something becomes a possible
obstruction when the same spot looks the same in MIN_SIGHTINGS pictures that span at least
MIN_SPAN_MS. Someone passing by looks different in each one.

For each new picture, everything we're already watching is one of these:

  still there  the spot looks as it did when last seen
  gone         the spot looks like an approved picture again, or turned out to be bare floor
  covered      neither, usually because someone is in front of it; leave it as it was

Two pictures can be checked at the same moment, and any step can be cut off. So saving what is being
watched is the one step that decides, and everything after it (history, alerts) works from what was
saved, gives way to a newer picture, and can be done again.
"""

from __future__ import annotations

import base64
import logging
import math
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np

from . import metrics
from .detection import GRID, Comparison, Picture, UnreadablePicture, align, box, compare, route_mask, same_thing, without_bare_floor
from .images import ImageStore
from .learning import apply_lessons, corrected_name, is_wary
from .places import end_findings
from .store import Finding, Lesson, RouteWatch, Store, WalkingRoute, WatchedThing, is_sample

if TYPE_CHECKING:
    from .ai_check import Answer, Checker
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
# The second opinion, for residents who turned it on (ai_check.py).
MAX_ASKED = 3  # answers about one thing, unless it is faint
ASK_AGAIN_MS = 60 * 60 * 1000
ASK_AT_ONCE = 2  # things in one picture
ASK_PER_DAY = 60  # things in one home
ASK_SECONDS = 30  # don't start with less time than this left
DAY_MS = 24 * 60 * 60 * 1000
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
        doubted=thing.doubted,
    )


class ObstructionFinder:
    def __init__(
        self,
        store: Store,
        images: ImageStore,
        namer: Callable[[], ObjectNamer] | None = None,
        checker: Callable[[], Checker] | None = None,
    ) -> None:
        self.store = store
        self.images = images
        self.namer = namer  # called when there is something to name; None leaves everything unnamed
        self.checker = checker  # called when there is something to ask; None if the AI isn't set up

    def check(
        self,
        account_id: str,
        camera: str,
        taken_ms: int,
        content: bytes,
        tell: Callable[[RouteWatch], object] = lambda watch: None,
        seconds_left: Callable[[], float] = lambda: math.inf,
    ) -> list[RouteWatch]:
        """Compare a new picture with the approved ones of every route on this camera, and remember
        what's new. One entry for each route the picture was used for, after calling `tell` with it.

        If something goes wrong with one route, the others are still checked before this raises.
        Calling it again with the same picture then only does what is left."""
        ids = {"account_id": account_id, "camera": camera, "taken_ms": taken_ms}
        routes = [r for r in self.store.list_routes(account_id) if r.camera == camera]
        if not routes:
            return []
        try:
            picture = Picture(content)
        except UnreadablePicture as exc:
            log.warning("route not checked: a picture can't be read", extra={**ids, "reason": str(exc)})
            return []
        watches: list[RouteWatch] = []
        failure: Exception | None = None
        for route in routes:
            try:
                if watch := self._check_route(route, picture, taken_ms, content, seconds_left):
                    watches.append(watch)
                    tell(watch)
            except Exception as exc:
                # One route's trouble must not keep the others from being checked.
                log.exception("route check failed", extra={**ids, "route": route.route_id})
                failure = failure or exc
        if failure:
            raise failure
        return watches

    def _check_route(
        self, route: WalkingRoute, picture: Picture, taken_ms: int, content: bytes, seconds_left: Callable[[], float]
    ) -> RouteWatch | None:
        account_id, camera, route_id = route.account_id, route.camera, route.route_id
        ids = {"account_id": account_id, "camera": camera, "route": route_id, "taken_ms": taken_ms}
        result: Comparison | None = None
        looks: dict[str, Look] = {}
        answers: dict[str, Answer | None] = {}
        ai = self._ai_on(account_id)
        for _ in range(5):  # two pictures can be processed at the same time
            old = self.store.get_watch(account_id, camera, route_id)
            version = old.version if old else 0
            if old and old.route_version == route.version and old.last_ms == taken_ms:
                # The same picture for two events, or this was cut off after saving. Only the rest is left.
                return self._finish(route, old, ids)
            if old is None or old.route_version != route.version:
                old = RouteWatch(account_id, camera, route.version, last_ms=route.taken_ms, route_id=route_id)
            if taken_ms <= old.last_ms:
                log.info("route not checked: a newer picture was already used", extra=ids)
                return None
            if result is None:
                try:
                    result = self._compare(route, picture)
                except UnreadablePicture as exc:
                    log.warning("route not checked: a picture can't be read", extra={**ids, "reason": str(exc)})
                    return None
            lessons = self.store.list_lessons(account_id)
            new = self._update(old, result, picture, taken_ms, lessons, ai)
            quieted = self._describe(new, content, lessons, looks)
            if ai and self._ask(route, new, result, content, answers, seconds_left):
                quieted += self._describe(new, content, lessons, looks)
            if quieted:
                log.info("kept quiet: the resident said so before", extra={**ids, "things": len(quieted)})
            new.version = version + 1
            if not self._is_current(route):
                log.info("route not checked: the route was changed at the same moment", extra=ids)
                return None
            if self.store.put_watch(new, expected_version=version):
                break
        else:
            raise RuntimeError("too many pictures at once")

        log.info(
            "route checked",
            extra={
                **ids,
                "problem": result.problem,
                "new_in_picture": len(result.objects or []),
                "watching": sum(not t.flagged_ms and not t.quiet for t in new.things),
                "possible_obstructions": sum(bool(t.flagged_ms) for t in new.things),
                "doubted": sum(t.doubted for t in new.things),
            },
        )
        return self._finish(route, new, ids)

    def _is_current(self, route: WalkingRoute) -> bool:
        return any(r.key == route.key and r.version == route.version for r in self.store.list_routes(route.account_id))

    def _finish(self, route: WalkingRoute, watch: RouteWatch, ids: dict) -> RouteWatch | None:
        """Bring the history in line with what is being watched. None if there is nothing to tell
        anyone, because a newer picture or a change of the route came in between."""
        newer = False
        for _ in range(5):
            self._keep_history(watch)
            if self.store.get_linked(route.account_id) is None:
                # The resident removed ClearPath while this was running. Keep nothing.
                self.store.delete_account(route.account_id)
                return None
            if not self._is_current(route):
                self._undo(route, watch)
                return None
            latest = self.store.get_watch(route.account_id, route.camera, route.route_id)
            if latest is None or latest.route_version != watch.route_version:
                return None
            if latest.version == watch.version:
                if newer:
                    log.info("a newer picture was checked at the same moment", extra=ids)
                return None if newer else watch
            # Whoever checked a newer picture tells people about it. But the history may have been
            # written in the wrong order, so go over it once more with the newest.
            newer = newer or latest.last_ms != watch.last_ms
            watch = latest
        raise RuntimeError("what is being watched kept changing")

    def _undo(self, route: WalkingRoute, watch: RouteWatch) -> None:
        """The resident changed or removed the route while a picture was being compared with the old one."""
        now = [r for r in self.store.list_routes(route.account_id) if r.key == route.key]
        if not now:
            self.store.remove_route(route.account_id, route.camera, route.route_id)
        mine = {watch.finding_id(t) for t in watch.things if t.flagged_ms}
        end_findings(self.store, route, watch.last_ms, "restarted" if now else "removed", only=mine)

    def _describe(self, watch: RouteWatch, content: bytes, lessons: list[Lesson], looks: dict[str, Look]) -> list[str]:
        """Name what is flagged, and quiet what the resident said is fine. The ids of the findings that ends."""
        self._name(watch, content, lessons, looks)
        return apply_lessons(watch, lessons)

    # ── The second opinion ────────────────────────────────────────────────

    def _ai_on(self, account_id: str) -> bool:
        if self.checker is None or is_sample(account_id):
            return False
        settings = self.store.get_ai(account_id)
        return bool(settings and settings.on)

    def _may_ask(self, account_id: str) -> bool:
        """Count one question. Reads the choice again, so nothing is sent once the resident turned it off."""
        for _ in range(5):
            settings = self.store.get_ai(account_id)
            if settings is None or not settings.on:
                return False
            now_ms = int(time.time() * 1000)
            today = now_ms // DAY_MS
            used = settings.used if settings.day == today else 0
            if used >= ASK_PER_DAY:
                log.warning("not asked: enough questions for today", extra={"account_id": account_id})
                return False
            if self.store.put_ai(replace(settings, day=today, used=used + 1, last_ms=now_ms, last_ok=False)):
                return True
        return False

    def _note_answer(self, account_id: str) -> None:
        for _ in range(5):
            settings = self.store.get_ai(account_id)
            if settings is None or self.store.put_ai(replace(settings, last_ok=True)):
                return

    def _ask(
        self,
        route: WalkingRoute,
        watch: RouteWatch,
        result: Comparison,
        content: bytes,
        answers: dict[str, Answer | None],
        seconds_left: Callable[[], float],
    ) -> bool:
        """Ask the AI about what was just flagged, and about faint things that stay. `answers` remembers
        what it said, because saving may need another try. Whether something is flagged that wasn't."""
        ids = {"account_id": watch.account_id, "camera": watch.camera}
        flagged_more = False
        # A faint thing is asked about every hour, for as long as the light stays like this: ClearPath itself
        # can't tell when something is put down there or taken away.
        for thing in watch.things if not result.problem else []:
            if thing.quiet or thing.seen_ms != watch.last_ms or (thing.asked >= MAX_ASKED and not thing.faint):
                continue
            if thing.ai_ms and watch.last_ms - thing.ai_ms < ASK_AGAIN_MS:
                continue
            waiting = thing.faint and not thing.flagged_ms and _is_obstruction(thing, wary=False)
            if not (waiting or thing.doubted or (thing.faint and thing.flagged_ms) or thing.flagged_ms == watch.last_ms):
                continue
            if thing.mask not in answers:
                if len(answers) >= ASK_AT_ONCE or seconds_left() < ASK_SECONDS or not self._may_ask(watch.account_id):
                    continue
                answers[thing.mask] = self._answer(route, thing, content)
            answer = answers[thing.mask]
            thing.ai_ms = watch.last_ms
            if answer is None:
                continue  # as if there were no AI
            doubted = thing.doubted
            thing.ai, thing.asked = answer.there, thing.asked + 1
            if doubted and not thing.doubted:
                thing.believed_ms = watch.last_ms
            if waiting and answer.there == "yes":
                thing.flagged_ms = watch.last_ms
                flagged_more = True
            elif thing.faint and answer.there == "no":
                thing.flagged_ms, thing.name, thing.look, thing.looks = 0, None, "", 0  # gone, or never there
            if answer.there == "yes" and not thing.name:
                thing.name = answer.what
            log.info("second opinion", extra={**ids, "answer": answer.there, "faint": thing.faint, "try": thing.asked})
        return flagged_more

    def _answer(self, route: WalkingRoute, thing: WatchedThing, content: bytes) -> Answer | None:
        try:
            # The clear picture the route was drawn on, and the one added last.
            spot = box(_unpack(thing.mask), (0, 0))
            times = dict.fromkeys([route.taken_ms, *route.also_clear[-1:]])
            clear = [p for ms in times if (p := self.images.get_reference(route.account_id, route.camera, ms))]
            if not clear:
                return None
            answer = self.checker().ask([(p, spot) for p in clear], (content, thing.box))
        except Exception:
            metrics.count("AiChecksFailed")
            log.exception("no second opinion", extra={"account_id": route.account_id})
            return None
        self._note_answer(route.account_id)
        return answer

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
                # Not if a newer picture showed it again in the meantime.
                self.store.end_finding(watch.account_id, finding.id, watch.last_ms, "cleared", seen_until=watch.last_ms)

    def _compare(self, route: WalkingRoute, picture: Picture) -> Comparison:
        """Compare with every approved picture. Something is new only if none of them explains it."""
        content = self.images.get_reference(route.account_id, route.camera, route.taken_ms)
        if content is None:
            # The page asks the resident to choose a clear picture again.
            log.error("the approved picture is missing", extra={"account_id": route.account_id, "camera": route.camera})
            return Comparison("missing", (0, 0), None, [])
        first, mask = Picture(content), route_mask(route.points)
        approved = [first]
        for taken_ms in route.also_clear:
            content = self.images.get_reference(route.account_id, route.camera, taken_ms)
            if content is not None:
                approved.append(align(first, Picture(content), mask))
        results = [compare(one, picture, mask) for one in approved]
        usable = [r for r in results if r.problem is None]
        if not usable:
            return results[0]
        nearest, best = min(
            ((a, r) for a, r in zip(approved, results, strict=True) if r.problem is None), key=lambda x: int(x[1].changed.sum())
        )
        changed = np.logical_and.reduce([r.changed for r in usable])
        objects = [o for o in best.objects if all(_covers(r.changed, o) >= CLEAR for r in usable)]
        # Only now, and with the approved picture nearest in light: the others would hide more than they should.
        rest = without_bare_floor(nearest, picture, Comparison(None, best.shift, changed, objects), mask)
        if rest.bare is not None:
            rest.faint = [o for o in objects if not any(_same_spot(o, kept) for kept in rest.objects)]
        return rest

    def _update(
        self,
        old: RouteWatch,
        result: Comparison,
        picture: Picture,
        taken_ms: int,
        lessons: list[Lesson],
        ai: bool = False,  # whether the resident wants a second opinion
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
        faint = (result.faint or []) if ai else []
        all_changed = result.changed if result.bare is None else result.changed | result.bare
        for thing in old.things:
            mask = _unpack(thing.mask)
            if not ai and thing.doubted:
                # The AI was turned off, so there's no one to doubt it any more.
                thing = replace(thing, ai=None, believed_ms=taken_ms)
            like_floor = result.bare is not None and _covers(result.bare, mask) >= OVERLAP and _covers(result.changed, mask) < CLEAR
            if ai and like_floor and thing.ai == "yes":
                thing = replace(thing, faint=True)  # the light changed, but the AI saw something there
            if thing.faint:
                # Only the AI can tell it from the floor, unless the light is as in the approved picture again.
                if not ai or (result.bare is None and _covers(result.changed, mask) < CLEAR):
                    continue
            elif like_floor:
                # It still looks as it did, but what it looks like is the floor without the glare.
                log.info("not a thing: bare floor", extra={"account_id": old.account_id, "camera": old.camera})
                continue
            if thing.seen_ms not in earlier:
                content = self.images.get_picture(old.account_id, old.camera, thing.seen_ms)
                earlier[thing.seen_ms] = Picture(content) if content else None
            before = earlier[thing.seen_ms]
            if before is None:
                # Its picture has been deleted by the 7-day rule, so go by the spot alone.
                still_there = any(_same_spot(mask, o) for o in [*result.objects, *(result.faint or [])])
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
                if not thing.flagged_ms and not thing.quiet and not thing.faint and _is_obstruction(thing, wary):
                    thing.flagged_ms = taken_ms
                    log.info(
                        "possible obstruction found",
                        extra={"account_id": old.account_id, "camera": old.camera, "since_ms": thing.first_ms},
                    )
            elif _covers(all_changed if thing.faint else result.changed, mask) < CLEAR:
                if thing.flagged_ms:
                    log.info("possible obstruction gone", extra={"account_id": old.account_id, "camera": old.camera})
                continue
            else:
                thing = replace(thing, covered=thing.covered + 1)
                if not thing.flagged_ms and thing.covered >= MAX_COVERED:
                    continue
            things.append(thing)

        # Skip what we just saw again, and anything in front of a possible obstruction.
        for mask, is_faint in [*((o, False) for o in result.objects), *((o, True) for o in faint)]:
            if not is_faint:  # what can be told from the floor goes before what can't
                things = [t for t in things if not t.faint or t.flagged_ms or not _same_spot(mask, _unpack(t.mask))]
            known = [_unpack(t.mask) for t in things if t.flagged_ms or t.seen_ms == taken_ms]
            if not any(_same_spot(mask, k) for k in known):
                things.append(
                    WatchedThing(
                        faint=is_faint,
                        mask=_pack(mask),
                        first_ms=taken_ms,
                        seen_ms=taken_ms,
                        counted_ms=taken_ms,
                        shift=result.shift,
                        box=box(mask, result.shift),
                    )
                )
        # If there are too many, keep the possible obstructions and the newest of the rest.
        things.sort(key=lambda t: (bool(t.flagged_ms), not t.faint, t.seen_ms, t.sightings), reverse=True)
        return replace(
            old,
            last_ms=taken_ms,
            checked_ms=taken_ms,
            problem=None,
            problem_count=0,
            problem_since_ms=0,
            glare_gone=result.bare is not None,
            things=things[:MAX_THINGS],
        )
