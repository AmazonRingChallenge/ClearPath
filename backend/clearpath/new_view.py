"""Finding a walking route again after the camera moved.

Given the approved picture with the route on it and a picture from the new angle, this works out
where the route's corners are now, so the resident only has to confirm it. Like detection.py it
runs here with numpy: no picture leaves the account.

One pair of pictures (where_now):

  1. find spots that are easy to recognise in both pictures, such as the corners of a door frame
  2. pair up the spots that look alike
  3. find the one camera movement that explains the most pairs, and move the route the same way

Wide cameras bend straight lines, more towards the edges of the picture, so points are turned into
directions from the camera first. How much this camera bends them isn't known: BENDS are tried.

If the camera was carried to another place, near and far things move differently, and no single
movement fits everything. The floor is flat, so pairs on and around the route decide then.

A wrong guess could have ClearPath watch the wrong floor. So this gives up rather than guess when
too little matches, and what it finds is only ever a suggestion.

Which picture to use (suggest): people set the camera off, so they are often in the newest one.
Of the last few that show the new view, the one most like the others is the emptiest.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

from .detection import COLOURLESS, HEIGHT, MIN_BRIGHTNESS, TOP_ROWS, WIDTH, UnreadablePicture, _blur, _correlation, _grow

Point = tuple[float, float]

SCALES = (1.0, 0.71, 0.5, 0.36)  # so that things can be nearer or further than before
SPOTS_PER_SCALE = (500, 350, 250, 150)
DIRECTIONS = 8  # of edges, in the description of a spot
REACH = 13  # pixels around a spot that describe it
TILTS = (0.0, -20.0, 20.0)  # degrees the camera may have been turned on its side
MAX_LIKENESS_RATIO = 0.86  # to the second most alike spot; repeating patterns aren't recognisable

BENDS = (20.0, 40.0, 50.0, 58.0, 66.0)  # degrees from the middle of the picture to its side
TRIES = 700  # movements tried for each bend
CLOSE = 4.0  # pixels
MIN_PAIRS = 18
MIN_FLOOR_PAIRS = 10
# Two pictures of different rooms had at most 17 pairs that fit by chance.
SURE_FITS = 40
SURE_SHARE = 0.65  # when this many of all pairs fit, the camera only turned, and the floor went along
SURE_ON_FLOOR, SOME_SHARE = 8, 0.3  # otherwise the floor itself must have fitted

MIN_VISIBLE = 0.45  # share of the route that must still be in the picture
TOP = 0.12  # as walking_routes.TOP_BAND
STRAIGHT = 0.006  # how far off a line a corner may be before it's needed, as a share of the picture

LOOK_BACK = 6  # pictures
SAME_VIEW = 0.5  # correlation between two pictures taken from the same place
SMALL = (160, 90)


@dataclass
class _Spots:
    at: np.ndarray  # x, y in working pixels
    looks: np.ndarray  # one row for each spot, of length 1


def _read(content: bytes) -> np.ndarray:
    try:
        image = Image.open(io.BytesIO(content), formats=["JPEG"])
        image.draft("L", (WIDTH, HEIGHT))
        image = image.convert("L").resize((WIDTH, HEIGHT), Image.Resampling.BOX)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise UnreadablePicture(str(exc)) from exc
    return np.log(np.asarray(image, dtype=np.float32) + 12)


def _corners(a: np.ndarray, top: int, count: int) -> np.ndarray:
    """The clearest corners (x, y), spread over the picture."""
    dy, dx = np.gradient(_blur(a, 1.0))
    xx, yy, xy = (_blur(g, 1.5) for g in (dx * dx, dy * dy, dx * dy))
    strength = (xx + yy) / 2 - np.sqrt(((xx - yy) / 2) ** 2 + xy**2)
    edge = REACH + 1
    strength[: max(top, edge)] = strength[-edge:] = 0
    strength[:, :edge] = strength[:, -edge:] = 0
    peaks = (strength == _grow(strength, 2)) & (strength > 1e-5)
    y, x = np.nonzero(peaks)
    order = np.argsort(-strength[y, x])
    y, x = y[order], x[order]
    # No more than a fair share from any one part, or one busy curtain would use them all up.
    part = (y * 5 // a.shape[0]) * 8 + x * 8 // a.shape[1]
    rank = np.zeros(len(part), dtype=int)
    for p in np.unique(part):
        here = part == p
        rank[here] = np.arange(here.sum())
    keep = rank < max(4, count // 14)
    return np.stack([x[keep], y[keep]], axis=1)[:count]


class Scene:
    """A picture's spots. Describing them for a tilted camera is done only when needed."""

    def __init__(self, content: bytes) -> None:
        a = _read(content)
        self.scales = []
        for scale, count in zip(SCALES, SPOTS_PER_SCALE, strict=True):
            size = (round(WIDTH * scale), round(HEIGHT * scale))
            small = a if scale == 1 else np.asarray(Image.fromarray(a).resize(size, Image.Resampling.BOX))
            at = _corners(small, int(TOP_ROWS * scale) + REACH // 2, count)
            dy, dx = np.gradient(_blur(small, 0.8))
            self.scales.append((scale, at, dy, dx))

    def spots(self, tilt: float = 0.0) -> _Spots:
        parts = [((at + 0.5) / scale, _describe(dy, dx, at, tilt)) for scale, at, dy, dx in self.scales]
        return _Spots(*(np.concatenate(part) for part in zip(*parts, strict=True)))


def _describe(dy: np.ndarray, dx: np.ndarray, at: np.ndarray, tilt: float) -> np.ndarray:
    """What is around each spot: how strong the edges are in each direction, at 16 places."""
    turns = np.arange(DIRECTIONS) * 2 * np.pi / DIRECTIONS + np.radians(tilt)
    layers = np.stack([_blur(np.maximum(0, dx * np.cos(t) + dy * np.sin(t)) ** 2, 2.2) for t in turns])
    steps = np.linspace(-REACH * 0.72, REACH * 0.72, 4)
    gx, gy = (g.ravel() for g in np.meshgrid(steps, steps))
    c, s = np.cos(np.radians(tilt)), np.sin(np.radians(tilt))
    x = np.clip(np.rint(at[:, :1] + gx * c - gy * s).astype(int), 0, dx.shape[1] - 1)
    y = np.clip(np.rint(at[:, 1:] + gx * s + gy * c).astype(int), 0, dx.shape[0] - 1)
    looks = np.sqrt(layers[:, y, x]).transpose(1, 0, 2).reshape(len(at), DIRECTIONS * len(gx))
    looks /= np.linalg.norm(looks, axis=1, keepdims=True) + 1e-9
    looks = np.minimum(looks, 0.25)
    return looks / (np.linalg.norm(looks, axis=1, keepdims=True) + 1e-9)


def _pairs(before: _Spots, after: _Spots) -> tuple[np.ndarray, np.ndarray]:
    """Spots that are each other's best match, the clearest first: where before, where after."""
    if len(before.at) == 0 or len(after.at) == 0:
        return before.at[:0], after.at[:0]
    alike = before.looks @ after.looks.T
    best = alike.argmax(axis=1)
    mutual = alike.argmax(axis=0)[best] == np.arange(len(best))
    top = alike[np.arange(len(best)), best]
    # The same corner is found at several scales, so the runner-up must be somewhere else.
    near = np.abs(after.at[:, None] - after.at[best][None]).max(axis=2).T < 8
    second = np.where(near, -1, alike).max(axis=1)
    ratio = np.sqrt(np.maximum(0, 1 - top) / np.maximum(1e-6, 1 - second))
    keep = np.flatnonzero(mutual & (ratio < MAX_LIKENESS_RATIO))
    keep = keep[np.argsort(ratio[keep])]
    return before.at[keep], after.at[best[keep]]


# ── The camera's movement ──────────────────────────────────────────────────


def _to_rays(points: np.ndarray, bend: float) -> np.ndarray:
    d = np.asarray(points, dtype=np.float64) - (WIDTH / 2, HEIGHT / 2)
    r = np.hypot(d[..., 0], d[..., 1]) + 1e-9
    angle = r * np.radians(bend) / (WIDTH / 2)
    return np.stack([d[..., 0] / r * np.sin(angle), d[..., 1] / r * np.sin(angle), np.cos(angle)], axis=-1)


def _to_points(rays: np.ndarray, bend: float) -> np.ndarray:
    side = np.hypot(rays[..., 0], rays[..., 1]) + 1e-12
    r = np.arctan2(side, rays[..., 2]) / np.radians(bend) * (WIDTH / 2)
    return np.stack([rays[..., 0] / side * r + WIDTH / 2, rays[..., 1] / side * r + HEIGHT / 2], axis=-1)


def _equations(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Two rows for each pair of rays: the moved ray must point the same way as its partner."""
    zero = np.zeros_like(a)
    x, y, z = (b[..., i : i + 1] for i in range(3))
    rows = [np.concatenate([zero, -z * a, y * a], axis=-1), np.concatenate([z * a, zero, -x * a], axis=-1)]
    return np.concatenate(rows, axis=-2)


def _movements(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """The 3x3 movement for each group of pairs, best fit if there are more than four."""
    e = _equations(a, b)
    _, vectors = np.linalg.eigh(np.swapaxes(e, -1, -2) @ e)
    m = vectors[..., 0].reshape(*e.shape[:-2], 3, 3)
    # Up to its sign: what was in front of the camera must still be.
    front = np.einsum("...ij,...nj,...ni->...n", m, a, b)
    return m * np.where(np.median(front, axis=-1) < 0, -1.0, 1.0)[..., None, None]


def _misses(m: np.ndarray, a: np.ndarray, after: np.ndarray, bend: float) -> np.ndarray:
    return np.linalg.norm(_to_points(a @ np.swapaxes(m, -1, -2), bend) - after, axis=-1)


def _best(before: np.ndarray, after: np.ndarray, bend: float, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """The movement that fits the most pairs, and which pairs those are."""
    a, b = _to_rays(before, bend), _to_rays(after, bend)
    n = len(a)
    # Clear pairs are at the front; half of the tries use only those.
    limits = np.where(np.arange(TRIES) % 2, n, max(8, min(n, n // 3)))
    picks = np.argsort(rng.random((TRIES, n)) + (np.arange(n) >= limits[:, None]), axis=1)[:, :4]
    m = _movements(a[picks], b[picks])
    misses = _misses(m, a, after, bend)
    score = np.maximum(0, 1 - (misses / CLOSE) ** 2).sum(axis=1)
    m = m[score.argmax()]
    for _ in range(4):
        fits = _misses(m, a, after, bend) < CLOSE
        if fits.sum() < 6:
            break
        m = _movements(a[fits], b[fits])
    return m, _misses(m, a, after, bend) < CLOSE


# ── The route ──────────────────────────────────────────────────────────────


@dataclass
class Movement:
    """How points in the approved picture moved to where they are in the new one."""

    matrix: np.ndarray
    bend: float
    pairs: int
    fits: int  # how many pairs it explains
    floor_fits: int  # and how many of those are on or right beside the route

    @property
    def sure(self) -> bool:
        share = self.fits / self.pairs
        on_floor = self.floor_fits >= SURE_ON_FLOOR and share >= SOME_SHARE
        return self.fits >= SURE_FITS and (share >= SURE_SHARE or on_floor)

    def __call__(self, points: np.ndarray) -> np.ndarray:
        """Not a number where a point is now behind the camera."""
        rays = _to_rays(points, self.bend) @ self.matrix.T
        moved = _to_points(rays, self.bend)
        moved[rays[..., 2] <= 0.05 * np.linalg.norm(rays, axis=-1)] = np.nan
        return moved


def find_movement(approved: Scene, new: Scene, points: list[Point]) -> Movement | None:
    """The best explanation, sure or not. None if almost nothing matches."""
    route = Image.new("1", (WIDTH, HEIGHT))
    ImageDraw.Draw(route).polygon([(x * WIDTH, y * HEIGHT) for x, y in points], fill=1)
    floor = _grow(np.asarray(route), 6)
    before = approved.spots()
    best: Movement | None = None
    for tilt in TILTS:
        a, b = _pairs(before, new.spots(tilt))
        if len(a) >= MIN_PAIRS:
            found = _explain(a, b, floor)
            if best is None or found.fits > best.fits:
                best = found
        if best and best.fits >= 5 * MIN_PAIRS:
            break
    return best


def _explain(before: np.ndarray, after: np.ndarray, floor: np.ndarray) -> Movement:
    """`floor` is the route and a little around it, in the approved picture."""
    rng = np.random.default_rng(0)  # the same pictures always give the same answer
    tried = [(*_best(before, after, bend, rng), bend) for bend in BENDS]
    matrix, fits, bend = max(tried, key=lambda t: int(t[1].sum()))
    on_floor = floor[np.minimum(before[:, 1], HEIGHT - 1).astype(int), np.minimum(before[:, 0], WIDTH - 1).astype(int)]
    if on_floor.sum() >= MIN_FLOOR_PAIRS:
        other, _ = _best(before[on_floor], after[on_floor], bend, rng)
        close = _misses(other, _to_rays(before, bend), after, bend) < CLOSE
        if (close & on_floor).sum() > max(MIN_FLOOR_PAIRS - 1, 1.3 * (fits & on_floor).sum()):
            matrix, fits = other, fits | close
    return Movement(matrix, bend, len(before), int(fits.sum()), int((fits & on_floor).sum()))


def _cut(points: list[Point], axis: int, limit: float, keep_above: bool) -> list[Point]:
    """The part of a shape on one side of a line."""

    def inside(p: Point) -> bool:
        return p[axis] >= limit if keep_above else p[axis] <= limit

    out: list[Point] = []
    for a, b in zip(points, [*points[1:], *points[:1]], strict=True):
        if inside(a):
            out.append(a)
        if inside(a) != inside(b):
            share = (limit - a[axis]) / (b[axis] - a[axis])
            out.append((a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share))
    return out


def _area(points: list[Point]) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, [*points[1:], *points[:1]], strict=True))) / 2


def _fewer(points: list[Point]) -> list[Point]:
    """Leave out corners that are practically on the line between their neighbours."""

    def off_line(i: int) -> float:
        a, p, b = points[i - 1], points[i], points[(i + 1) % len(points)]
        length = np.hypot(b[0] - a[0], b[1] - a[1])
        if length < 1e-9:
            return 0.0
        return float(abs((b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])) / length)

    points = list(points)
    while len(points) > 3:
        least = min(range(len(points)), key=off_line)
        if off_line(least) > STRAIGHT:
            break
        del points[least]
    return points


def _move_route(movement: Movement, points: list[Point]) -> list[Point] | None:
    """The part of the route that is in the new picture, or None if that's too little."""
    # Straight edges can become bent ones, so move some points along them too.
    size = np.array([WIDTH, HEIGHT])
    corners = np.array(points) * size
    steps = np.linspace(0, 1, 8, endpoint=False)[:, None]
    along = np.concatenate([a + (b - a) * steps for a, b in zip(corners, np.roll(corners, -1, axis=0), strict=True)])
    moved = movement(along) / size
    if np.isnan(moved).any():
        return None
    shape = [(float(x), float(y)) for x, y in moved]
    whole = _area(shape)
    for axis, limit, keep_above in ((0, 0.0, True), (0, 1.0, False), (1, TOP, True), (1, 1.0, False)):
        shape = _cut(shape, axis, limit, keep_above)
        if len(shape) < 3:
            return None
    if _area(shape) < MIN_VISIBLE * whole:
        return None
    return [(round(x, 4), round(y, 4)) for x, y in _fewer(shape)]


def where_now(approved: Scene, content: bytes, points: list[Point]) -> list[Point] | None:
    """The route's corners in another picture, or None if ClearPath can't tell."""
    movement = find_movement(approved, Scene(content), points)
    return _move_route(movement, points) if movement and movement.sure else None


# ── Which picture ──────────────────────────────────────────────────────────


class _Glance:
    """A small copy of a picture, to see quickly whether it can be used."""

    def __init__(self, taken_ms: int, content: bytes) -> None:
        self.taken_ms, self.content = taken_ms, content
        try:
            image = Image.open(io.BytesIO(content), formats=["JPEG"])
            image.draft("RGB", SMALL)
            image = image.convert("RGB").resize(SMALL, Image.Resampling.BOX)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise UnreadablePicture(str(exc)) from exc
        rgb = np.asarray(image, dtype=np.float32)[int(SMALL[1] * TOP) :]
        self.dark = float(rgb.mean()) < MIN_BRIGHTNESS
        self.grey = float((rgb.max(axis=2) - rgb.min(axis=2)).mean()) < COLOURLESS
        light = np.log(rgb.mean(axis=2) + 12)
        self.detail = light - _blur(light, 5.0)


def _emptiest_first(glances: list[_Glance]) -> list[_Glance]:
    """`glances` are of one view, newest first. Someone walking by is in a different place in each."""
    if len(glances) < 3:
        return glances
    usual = np.median([g.detail for g in glances], axis=0)
    return sorted(glances, key=lambda g: float(np.abs(g.detail - usual).mean()))


def suggest(
    approved: bytes, points: list[Point], recent: Iterable[int], get: Callable[[int], bytes | None]
) -> tuple[int, list[Point]] | None:
    """A picture of the new view and where the route is in it. `recent` has the times of the pictures
    taken since the approved one, newest first, and `get` reads one."""
    reference, scene = _Glance(0, approved), Scene(approved)
    glances = []
    for taken_ms in list(recent)[:LOOK_BACK]:
        try:
            content = get(taken_ms)
            glance = _Glance(taken_ms, content) if content else None
        except UnreadablePicture:
            continue
        # A picture in night vision could be matched, but it would make a poor new clear picture.
        if glance and not glance.dark and glance.grey == reference.grey:
            glances.append(glance)
    if not glances:
        return None
    # The camera may have moved more than once, so only what matches the newest one counts.
    newest = glances[0]
    view = [g for g in glances if g is newest or _correlation(g.detail, newest.detail) > SAME_VIEW]
    for glance in _emptiest_first(view)[:2]:
        if moved := where_now(scene, glance.content, points):
            return glance.taken_ms, moved
    return None
