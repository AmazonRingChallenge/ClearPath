"""Learning from the resident: what they said was wrong, and what keeps turning up.

Nothing is trained. When the resident says a finding was wrong, ClearPath keeps a lesson: the
spot, and 192 numbers for what it looked like (naming.py). There are four kinds:

  nothing   nothing was there: a shadow, a reflection, sun on the floor
  belongs   it's meant to be there: a rug, a chair that always stands there
  name      it was called the wrong thing
  habit     a tip about something that keeps turning up was put away

After "nothing" or "belongs", ClearPath stays quiet about that spot while it looks the same.
Anything that looks different is still pointed out, so a mistaken lesson can't hide a whole
part of the route. After two "nothing" lessons in one spot, it also waits longer before it
points out something new there. A "name" counts anywhere in the home.

The resident sees every lesson on /learned and can take it back, except a tip that was put away.
"""

from __future__ import annotations

import base64
import hashlib
import math
from array import array
from dataclasses import dataclass
from itertools import groupby

from .i18n import t
from .store import FINDING_DAYS, Finding, Lesson, RouteWatch, WatchedThing
from .things import THINGS

# How alike two looks must be, up to 1. Tried on public photos: the same thing in other light
# passed 9 times in 10, and something new put in the same spot was still told apart 8 times in 10.
SAME_LOOK = 0.85
SAME_SPOT = 0.3  # overlap of two boxes, as a share of both together
WARY_AFTER, WARY_DAYS = 2, 90
MAX_LESSONS = 100

DAY_MS = 24 * 60 * 60 * 1000
SEPARATE_MS = 12 * 60 * 60 * 1000  # findings closer together than this are one occasion
NAMED_TIMES, UNNAMED_TIMES = 3, 4
MAX_HABITS = 2


def alike(a: str, b: str) -> float:
    """Cosine similarity of two packed looks. 0 if either is missing."""
    if not a or not b or len(a) != len(b):
        return 0.0
    x, y = (array("b", base64.b64decode(v)) for v in (a, b))
    size = math.sqrt(sum(i * i for i in x) * sum(i * i for i in y))
    return sum(i * j for i, j in zip(x, y, strict=True)) / size if size else 0.0


def overlap(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    wide, high = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    shared = max(wide, 0) * max(high, 0)
    both = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - shared
    return shared / both if both else 0.0


def _same_spot(lesson: Lesson, camera: str, box: list[float]) -> bool:
    return lesson.camera == camera and overlap(lesson.box, box) >= SAME_SPOT


def is_wary(lessons: list[Lesson], camera: str, box: list[float], now_ms: int) -> bool:
    """Whether this spot has fooled ClearPath often enough to wait for more pictures."""
    since = now_ms - WARY_DAYS * DAY_MS
    times = sum(x.kind == "nothing" and x.at_ms > since and _same_spot(x, camera, box) for x in lessons)
    return times >= WARY_AFTER


def corrected_name(look: str, lessons: list[Lesson]) -> tuple[bool, str | None]:
    """Whether the resident has named something that looks like this, and what they said. Newest first."""
    for lesson in lessons:
        if lesson.kind == "name" and alike(lesson.look, look) >= SAME_LOOK:
            return True, lesson.name
    return False, None


def _quiet_because(thing: WatchedThing, camera: str, lessons: list[Lesson]) -> str | None:
    for lesson in lessons:
        if lesson.kind not in ("nothing", "belongs"):
            continue
        if lesson.id == thing.quiet:
            return lesson.id
        if _same_spot(lesson, camera, thing.box) and alike(lesson.look, thing.look) >= SAME_LOOK:
            return lesson.id
    return None


def apply_lessons(watch: RouteWatch, lessons: list[Lesson]) -> list[str]:
    """Quiet what the resident said is fine, and undo that where the lesson is gone. Changes `watch`.
    Returns the ids of the findings that this ends."""
    ended = []
    for thing in watch.things:
        if not thing.flagged_ms and not thing.quiet:
            continue
        thing.quiet = _quiet_because(thing, watch.camera, lessons)
        if thing.quiet and thing.flagged_ms:
            ended.append(watch.finding_id(thing))
            thing.flagged_ms = 0
    return ended


# ── Habits ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Habit:
    id: str
    title: str
    text: str
    link: tuple[str, str] | None = None  # address and label


def _occasions(findings: list[Finding]) -> int:
    count, last = 0, -SEPARATE_MS
    for ms in sorted(f.flagged_ms for f in findings):
        if ms - last >= SEPARATE_MS:
            count, last = count + 1, ms
    return count


def habits(findings: list[Finding], lessons: list[Lesson], now_ms: int) -> list[Habit]:
    """What keeps turning up on the routes, with something to try. It's about things, never about who left them."""
    put_away = {x.id: x.at_ms for x in lessons if x.kind == "habit"}
    # The things that were really there. "Restarted" and "removed" say nothing against that.
    real = sorted((f for f in findings if f.ended != "dismissed" and not f.doubted), key=lambda f: (f.name or "", f.flagged_ms))
    found: list[tuple[int, Habit]] = []

    def add(key: str, times_needed: int, those: list[Finding], title: str, text: str) -> None:
        id = f"habit-{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        # After "not now", only what turned up since then counts.
        times = _occasions([f for f in those if f.flagged_ms > put_away.get(id, 0)])
        if times >= times_needed:
            found.append((times, Habit(id, title, text.replace("{times}", str(times)))))

    for name, group in groupby(real, key=lambda f: f.name):
        if name in THINGS and THINGS[name].tip:
            thing = THINGS[name]
            phrase = t(thing.phrase)
            words = {"thing": phrase, "Thing": phrase[0].upper() + phrase[1:], "days": FINDING_DAYS}
            if thing.plural:
                text = t("{Thing} have been on your walking route {times} times in the last {days} days.", **words)
            else:
                text = t("{Thing} has been on your walking route {times} times in the last {days} days.", **words)
            called = t(name)
            title = t("{Name}, again", name=called, Name=called[0].upper() + called[1:])
            add(name, NAMED_TIMES, list(group), title, f"{text} {t(thing.tip)}")

    unnamed = [f for f in real if not f.name]
    while unnamed:
        first = unnamed[0]
        here = [f for f in unnamed if f is first or (f.camera == first.camera and overlap(f.box, first.box) >= SAME_SPOT)]
        unnamed = [f for f in unnamed if f not in here]
        # To a tenth of the picture, so the same spot keeps its id as older findings drop out.
        middle = [round((first.box[i] + first.box[i + 2]) * 5) for i in (0, 1)]
        text = t(
            "Something has been in the same spot on your walking route {times} times in the last {days} days. "
            "Would a shelf, a hook or a basket close by help?",
            days=FINDING_DAYS,
        )
        add(f"{first.camera} {middle}", UNNAMED_TIMES, here, t("The same spot, again"), text)

    light = [x for x in lessons if x.kind == "nothing" and x.at_ms > now_ms - FINDING_DAYS * DAY_MS]
    if len([x for x in light if x.at_ms > put_away.get("habit-light", 0)]) >= NAMED_TIMES:
        text = t(
            "You've told ClearPath a few times that nothing was there. Often that's light on the floor. "
            "A clear picture taken in that light helps the most."
        )
        found.append((0, Habit("habit-light", t("Light may be fooling ClearPath"), text, ("/routes", t("Add a clear picture")))))

    found.sort(key=lambda pair: -pair[0])
    return [habit for _, habit in found[:MAX_HABITS]]
