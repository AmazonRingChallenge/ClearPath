"""Finding what is new on a walking route, by comparing two pictures.

Everything runs here with numpy: no picture leaves the account, nothing is trained
on pictures, and nothing looks for people or faces. A person in the picture is just
something new; obstructions.py tells people from things by whether they stay put.

The camera's light changes all day (a door opens, the floor shines, the sun moves), so
brightness and colour say little. What an object adds is hard edges where the approved
picture had none, so that is what this looks for:

  1. line the two pictures up, in case the camera was nudged
  2. keep edges in the new picture that the approved one doesn't have nearby
  3. group them, and drop groups that are too small for the width of the route there
  4. drop groups where the floor's own pattern still shows through (shadow or light)

Shiny floors need one more step. If the approved picture was taken with a door open, its glare can hide
the floorboards. Close the door, and the bare boards themselves look new. without_bare_floor() handles that.

Masks are grids of CELL-pixel squares, lined up with the approved picture.
"""

from __future__ import annotations

import copy
import io
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

WIDTH, HEIGHT, CELL = 640, 360, 4
GRID = (HEIGHT // CELL, WIDTH // CELL)

TOP_ROWS = int(HEIGHT * 0.12)  # Ring's watermark, as in walking_routes.TOP_BAND
MAX_SHIFT = 24  # pixels; beyond this the drawn route no longer fits the floor
MIN_BACKGROUND_MATCH = 0.7  # share of the approved picture's edges, off the route, still there
MIN_BRIGHTNESS = 25  # 0-255
COLOURLESS = 6  # night vision pictures are grey; mean difference between colour channels

EDGE = 0.045  # change in log brightness per pixel that counts as a hard edge
MIN_WIDTH_SHARE = 0.12  # of the route's width where the object stands
MIN_CELLS_WIDE, MIN_CELLS_HIGH, MIN_CELLS = 3, 2, 8
# Change in the log ratio of two colour channels. Light changes it a little, other materials a lot.
SAME_TINT, OTHER_TINT = 0.04, 0.3
FLOOR_SHOWS_THROUGH, FLOOR_PARTLY_SHOWS = 0.55, 0.3  # correlation with the approved picture's floor pattern

# Glare in the approved picture that is gone from the new one, and what bare floor looks like then.
GLARE = 5.2  # log brightness at which a floor shines so much that its pattern may be gone
GLARE_SHARE = 0.04  # of the route
GLARE_GONE = 0.3  # how much darker, in logs, those spots must be now
MOSTLY_DIFFERENT = 0.45  # share of a new thing that isn't floor, from which all of it stays
BOARDS_MATCH = 0.35  # correlation of the floor's pattern in a small patch
COLOURED_FLOOR = 0.25  # a floor greyer than this has no colour to go by
FLOOR_TINT = (0.5, 1.9)  # how much paler or deeper than the rest of the floor light can make it look
OTHER_HUE = 0.25  # as OTHER_TINT, but across the line from grey to the floor's colour; double where glare was
SAME_THING = 0.6  # correlation between two pictures of the same spot


class UnreadablePicture(Exception):
    pass


class Picture:
    """A picture at working size, with the layers the comparison needs."""

    def __init__(self, content: bytes) -> None:
        try:
            image = Image.open(io.BytesIO(content), formats=["JPEG"])
            image.draft("RGB", (WIDTH, HEIGHT))  # decodes a large JPEG at a lower size, much faster
            image = image.convert("RGB").resize((WIDTH, HEIGHT), Image.Resampling.BOX)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise UnreadablePicture(str(exc)) from exc
        rgb = np.asarray(image, dtype=np.float32)
        below = rgb[TOP_ROWS:]
        self.brightness = float(below.mean())
        self.colour = float((below.max(axis=2) - below.min(axis=2)).mean())
        logs = np.log(rgb + 12)  # in logs, a change of light is roughly the same everywhere
        # Each colour channel on its own: a blue box can be exactly as bright as a brown floor.
        channels = [logs[..., i] for i in range(3)]
        fine = [_blur(c, 1.2) for c in channels]
        self.edges = np.sqrt(np.mean([_edges(f) ** 2 for f in fine], axis=0))
        self.pattern = np.stack([f - _blur(c, 3.0) for f, c in zip(fine, channels, strict=True)])
        self.tint = np.stack([logs[..., 0] - logs[..., 1], logs[..., 2] - logs[..., 1]])
        self.light = logs.mean(axis=2)

    def shifted(self, layer: np.ndarray, shift: tuple[int, int]) -> np.ndarray:
        """A layer moved back so that it lines up with the approved picture."""
        if layer.ndim == 3:
            return np.stack([self.shifted(channel, shift) for channel in layer])
        dy, dx = shift
        padded = np.pad(layer, MAX_SHIFT, mode="edge")
        return padded[MAX_SHIFT + dy : MAX_SHIFT + dy + HEIGHT, MAX_SHIFT + dx : MAX_SHIFT + dx + WIDTH]


@dataclass
class Comparison:
    problem: str | None  # why the pictures can't be compared: moved, night, dark
    shift: tuple[int, int] = (0, 0)  # how far the view moved (down, right), in working pixels
    changed: np.ndarray | None = None  # every cell with something new
    objects: list[np.ndarray] | None = None  # one mask for each new thing big enough to matter
    bare: np.ndarray | None = None  # cells that looked new, but turned out to be bare floor
    faint: list[np.ndarray] | None = None  # the objects that were taken out for that reason


# ── Small image tools ──────────────────────────────────────────────────────


def _blur(a: np.ndarray, sigma: float) -> np.ndarray:
    radius = int(3 * sigma + 0.5)
    kernel = np.exp(-(np.arange(-radius, radius + 1) ** 2) / (2 * sigma**2)).astype(np.float32)
    kernel /= kernel.sum()
    for axis in (0, 1):
        pad = [(radius, radius) if i == axis else (0, 0) for i in (0, 1)]
        padded = np.pad(a, pad, mode="edge")
        n = a.shape[axis]
        a = sum(k * padded.take(range(i, i + n), axis=axis) for i, k in enumerate(kernel))
    return a


def _edges(a: np.ndarray) -> np.ndarray:
    dy, dx = np.gradient(a)
    return np.hypot(dx, dy)


def _grow(a: np.ndarray, radius: int) -> np.ndarray:
    """The largest value within `radius` cells."""
    for axis in (0, 1):
        pad = [(radius, radius) if i == axis else (0, 0) for i in (0, 1)]
        padded = np.pad(a, pad, mode="constant")
        n = a.shape[axis]
        a = np.max([padded.take(range(i, i + n), axis=axis) for i in range(2 * radius + 1)], axis=0)
    return a


def _shrink(a: np.ndarray, radius: int) -> np.ndarray:
    return ~_grow(~a, radius)


def _cells(a: np.ndarray) -> np.ndarray:
    """The mean of each cell. For a mask, that's the share of its pixels that are set."""
    return a.reshape(GRID[0], CELL, GRID[1], CELL).mean(axis=(1, 3))


def _pixels(mask: np.ndarray) -> np.ndarray:
    return mask.repeat(CELL, axis=0).repeat(CELL, axis=1)


def _groups(mask: np.ndarray) -> list[np.ndarray]:
    left = {(int(r), int(c)) for r, c in np.argwhere(mask)}
    groups = []
    while left:
        todo, group = [left.pop()], np.zeros_like(mask)
        while todo:
            r, c = todo.pop()
            group[r, c] = True
            near = {(r + i, c + j) for i in (-1, 0, 1) for j in (-1, 0, 1)} & left
            left -= near
            todo.extend(near)
        groups.append(group)
    return groups


def _filled(group: np.ndarray) -> np.ndarray:
    """Fill an outline: cells with the group on both sides, across and down."""

    def between(axis: int) -> np.ndarray:
        before = np.logical_or.accumulate(group, axis=axis)
        after = np.flip(np.logical_or.accumulate(np.flip(group, axis), axis=axis), axis)
        return before & after

    return between(0) & between(1)


def _correlation(a: np.ndarray, b: np.ndarray) -> float:
    a, b = a - a.mean(), b - b.mean()
    size = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum()) / size if size > 1e-6 else 0.0


# ── Comparing ──────────────────────────────────────────────────────────────


def route_mask(points: list[tuple[float, float]]) -> np.ndarray:
    image = Image.new("1", (WIDTH, HEIGHT))
    ImageDraw.Draw(image).polygon([(x * WIDTH, y * HEIGHT) for x, y in points], fill=1)
    return _cells(np.asarray(image)) > 0.5


def align(first: Picture, other: Picture, route: np.ndarray) -> Picture:
    """Line up a second approved picture with the one the route was drawn on."""
    shift = _find_shift(first, other)
    if max(map(abs, shift)) > MAX_SHIFT or not _same_view(first, other.shifted(other.edges, shift), route):
        # Day and night pictures can be too different to line up. Assume the camera hasn't moved.
        return other
    moved = copy.copy(other)
    for name in ("edges", "light", "pattern", "tint"):
        setattr(moved, name, other.shifted(getattr(other, name), shift))
    return moved


def _find_shift(reference: Picture, current: Picture) -> tuple[int, int]:
    """Phase correlation: finds a movement of the whole view even if part of it is covered."""
    window = np.outer(np.hanning(HEIGHT - TOP_ROWS), np.hanning(WIDTH))
    a, b = (np.fft.rfft2(np.minimum(p.edges[TOP_ROWS:], 0.2) * window) for p in (reference, current))
    cross = np.conj(a) * b
    peak = _blur(np.fft.fftshift(np.fft.irfft2(cross / (np.abs(cross) + 1e-6), s=window.shape)), 1.0)
    dy, dx = np.unravel_index(int(peak.argmax()), peak.shape)
    return int(dy) - peak.shape[0] // 2, int(dx) - peak.shape[1] // 2


def _same_view(reference: Picture, edges: np.ndarray, route: np.ndarray) -> bool:
    """Whether the room around the route still has the edges it had."""
    around = ~_grow(_pixels(route), 8)
    around[:TOP_ROWS] = False
    landmarks = (reference.edges > EDGE) & around
    if not landmarks.any():
        return True
    found = _grow(edges, 1) > EDGE / 2
    by_chance = found[around].mean()
    return bool((found[landmarks].mean() - by_chance) / (1 - by_chance + 1e-6) > MIN_BACKGROUND_MATCH)


def compare(reference: Picture, current: Picture, route: np.ndarray) -> Comparison:
    if current.brightness < MIN_BRIGHTNESS:
        return Comparison("dark")
    if (current.colour < COLOURLESS) != (reference.colour < COLOURLESS):
        # Night vision lights the room differently, so every edge changes.
        return Comparison("night")
    shift = _find_shift(reference, current)
    if max(map(abs, shift)) > MAX_SHIFT:
        return Comparison("moved")
    edges = current.shifted(current.edges, shift)
    if not _same_view(reference, edges, route):
        return Comparison("moved")

    # Things at the very edge of the route, like bedding, don't block it.
    inside = _shrink(route, 1)
    new_edges = edges - _grow(reference.edges, 4) > EDGE
    outline = (_cells(new_edges) > 0.12) & inside
    joined = _shrink(_grow(outline, 2), 2) | outline
    changed, objects = np.zeros(GRID, dtype=bool), []
    for group in _groups(joined):
        filled = _filled(group) & inside
        if filled.sum() < MIN_CELLS or _only_light(reference, current, shift, filled, inside, new_edges):
            continue
        changed |= filled
        if _big_enough(filled, route):
            objects.append(filled)
    return Comparison(None, shift, changed, objects)


def _big_enough(mask: np.ndarray, route: np.ndarray) -> bool:
    rows, columns = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    wide, high = columns[-1] - columns[0] + 1, rows[-1] - rows[0] + 1
    # Far away, both the route and the object look smaller, so compare the two where it stands.
    route_width = route[rows[-1]].sum()
    return wide >= max(MIN_CELLS_WIDE, MIN_WIDTH_SHARE * route_width) and high >= MIN_CELLS_HIGH


def without_bare_floor(reference: Picture, current: Picture, result: Comparison, route: np.ndarray) -> Comparison:
    """Take the bare floor out of what looks new, if glare in the approved picture has gone.

    What's left must differ from the floor in colour and pattern. That misses some wood-coloured things on
    a wooden floor, so it's only for this one case, and an approved picture in the new light avoids it."""
    if result.problem or not result.changed.any() or min(reference.colour, current.colour) < COLOURLESS:
        return result
    inside, shift = _shrink(route, 1), result.shift
    before, light = _cells(reference.light), _cells(current.shifted(current.light, shift))
    glare = inside & (before > GLARE)
    if glare.sum() < GLARE_SHARE * inside.sum() or np.median((before - light)[glare]) < GLARE_GONE:
        return result
    rest = inside & ~_grow(result.changed, 1)
    if rest.sum() < inside.sum() / 5:
        return result  # too little floor in view to know what it looks like
    tint = current.shifted(current.tint, shift)
    usual = np.median(tint[:, _pixels(rest)], axis=1)
    strength = float(np.hypot(*usual))
    if strength < COLOURED_FLOOR:
        return result
    # Light makes a floor look paler or deeper, which is along the line from grey to its colour.
    along, across = usual / strength, np.array([-usual[1], usual[0]]) / strength
    smooth = np.stack([_cells(_blur(channel, 2.0)) for channel in tint])
    depth, off = np.tensordot(along, smooth, 1) / strength, np.abs(np.tensordot(across, smooth, 1))
    floor = (depth > FLOOR_TINT[0]) & (depth < FLOOR_TINT[1]) & (off < np.where(before > GLARE, 2 * OTHER_HUE, OTHER_HUE))
    floor |= _local_match(reference.pattern, current, shift) > BOARDS_MATCH

    left = np.zeros(GRID, dtype=bool)
    for group in _groups(result.changed):
        different = group & ~floor
        if different.sum() < MOSTLY_DIFFERENT * group.sum():
            different &= _grow(_shrink(different, 1), 1)  # drop threads between the boards
            left |= different
        else:
            left |= group
    changed, objects = np.zeros(GRID, dtype=bool), []
    for part in _groups(_shrink(_grow(left, 2), 2) & result.changed | left):
        filled = _filled(part) & result.changed
        if filled.sum() < MIN_CELLS:
            continue
        changed |= filled
        if _big_enough(filled, route):
            objects.append(filled)
    return Comparison(None, shift, changed, objects, result.changed & ~changed)


def _local_match(pattern: np.ndarray, current: Picture, shift: tuple[int, int]) -> np.ndarray:
    """For each cell, the correlation between the floor's pattern before and now in a small patch around it."""

    def patch(a: np.ndarray) -> np.ndarray:
        return _cells(_blur(a.mean(axis=0), 4.0))

    before, best = patch(pattern**2), np.full(GRID, -1.0)
    for dy in (-1, 0, 1):  # the pictures may line up a little differently
        for dx in (-1, 0, 1):
            nudged = (int(np.clip(shift[0] + dy, -MAX_SHIFT, MAX_SHIFT)), int(np.clip(shift[1] + dx, -MAX_SHIFT, MAX_SHIFT)))
            now = current.shifted(current.pattern, nudged)
            best = np.maximum(best, patch(pattern * now) / np.sqrt(before * patch(now**2) + 1e-9))
    return best


def _pattern_match(before: np.ndarray, after: np.ndarray) -> float:
    """Correlation, clipped so that a shadow's own outline doesn't drown the floor's pattern."""
    limits = (2 * float(np.median(np.abs(d))) for d in (before, after))
    return _correlation(*(np.clip(d, -m, m) for d, m in zip((before, after), limits, strict=True)))


def _only_light(
    reference: Picture,
    current: Picture,
    shift: tuple[int, int],
    mask: np.ndarray,
    inside: np.ndarray,
    new_edges: np.ndarray,
) -> bool:
    """Whether this is still the same floor, just darker or brighter."""
    core = next((c for c in (_shrink(mask, 3), _shrink(mask, 2), _shrink(mask, 1)) if c.sum() >= 6), mask)
    pixels, around = _pixels(core), _pixels(_grow(mask, 4) & ~_grow(mask, 1) & inside)
    pattern = current.shifted(current.pattern, shift)
    before, after = reference.pattern[:, pixels], pattern[:, pixels]
    detail_before, detail_after = (float(np.median(np.abs(d))) for d in (before, after))
    match = _pattern_match(before, after)
    if not around.any():
        return match > FLOOR_SHOWS_THROUGH
    change = current.shifted(current.tint, shift) - reference.tint
    tint_change = max(abs(float(np.median(c[pixels]) - np.median(c[around]))) for c in change)
    if match > FLOOR_SHOWS_THROUGH and tint_change < OTHER_TINT:
        return True
    if current.colour < COLOURLESS:
        # In grey pictures there's no colour to tell a dark box from a shadow. Shadows matter
        # less there: the camera's own night light doesn't throw many it can see.
        return False
    if tint_change > SAME_TINT:
        return False
    # The colour is the floor's, so a weaker match will do. A plain floor has no pattern to
    # match at all: there, a shadow is darker and adds no detail of its own.
    light = current.shifted(current.light, shift) - reference.light
    level = float(np.median(light[around]))
    darker = float(np.median(light[pixels])) - level
    # Only part of a large shadow or patch of sun may be on the route. Then its edge is most of
    # what's here, so look at the floor on both sides of it. Colour and brightness must fit light
    # everywhere, or this would miss a chair with floor showing between its legs.
    everywhere = _pixels(mask)
    quiet = everywhere & ~_grow(new_edges, 4)
    if (
        quiet.sum() > everywhere.sum() / 3
        and max(float(np.quantile(np.abs(c[everywhere] - np.median(c[around])), 0.9)) for c in change) < 2 * SAME_TINT
        and float(np.quantile(light[everywhere], 0.05)) - level > -1.0
        and _pattern_match(reference.pattern[:, quiet], pattern[:, quiet]) > FLOOR_SHOWS_THROUGH
    ):
        return True
    return match > FLOOR_PARTLY_SHOWS or (-1.0 < darker < 0 and detail_after < detail_before + 0.012)


def similarity(
    a: Picture, a_shift: tuple[int, int], b: Picture, b_shift: tuple[int, int], mask: np.ndarray
) -> float:
    """How alike this spot looks in two pictures, up to 1. A box looks alike; someone who moved doesn't."""
    pixels = _pixels(_grow(mask, 1))
    first = a.shifted(a.pattern, a_shift)[:, pixels]
    best = 0.0
    for dy in (-2, 0, 2):  # the pictures may line up a little differently
        for dx in (-2, 0, 2):
            shift = (int(np.clip(b_shift[0] + dy, -MAX_SHIFT, MAX_SHIFT)), int(np.clip(b_shift[1] + dx, -MAX_SHIFT, MAX_SHIFT)))
            best = max(best, _correlation(first, b.shifted(b.pattern, shift)[:, pixels]))
    return best


def same_thing(*args) -> bool:
    return similarity(*args) > SAME_THING


def box(mask: np.ndarray, shift: tuple[int, int]) -> list[float]:
    """Left, top, right, bottom in the new picture, as shares of its width and height."""
    rows, columns = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    left, right = columns[0] * CELL + shift[1], (columns[-1] + 1) * CELL + shift[1]
    top, bottom = rows[0] * CELL + shift[0], (rows[-1] + 1) * CELL + shift[0]
    return [round(float(np.clip(v, 0, 1)), 4) for v in (left / WIDTH, top / HEIGHT, right / WIDTH, bottom / HEIGHT)]
