"""Finding the route again after the camera moved, on a drawn room seen from another angle."""

import io
import time

import numpy as np
import pytest
from PIL import Image
from test_obstructions import ROOM, picture
from test_walking_routes import CAMERA, Home, save

from clearpath.new_view import Movement, Scene, _fewer, _move_route, suggest, where_now
from clearpath.store import RouteWatch

ROUTE = [(0.42, 0.45), (0.58, 0.45), (0.75, 0.9), (0.25, 0.9)]
CLEAR = picture()
MINUTE = 60_000


def turned(yaw=0.0, pitch=0.0, roll=0.0, image=ROOM, light=1.0, person=None, seed=0) -> tuple[bytes, np.ndarray]:
    """The room after the camera turned (degrees), and the 3x3 matrix that moves points along."""
    y, p, r = np.radians([yaw, pitch, roll])
    turn = (
        np.array([[np.cos(y), 0, np.sin(y)], [0, 1, 0], [-np.sin(y), 0, np.cos(y)]])
        @ np.array([[1, 0, 0], [0, np.cos(p), -np.sin(p)], [0, np.sin(p), np.cos(p)]])
        @ np.array([[np.cos(r), -np.sin(r), 0], [np.sin(r), np.cos(r), 0], [0, 0, 1]])
    )
    lens = np.array([[900, 0, 640], [0, 900, 360], [0, 0, 1.0]])
    back = lens @ turn @ np.linalg.inv(lens)
    seen = image.transform(image.size, Image.Transform.PERSPECTIVE, tuple((back / back[2, 2]).ravel()[:8]), Image.Resampling.BILINEAR)
    pixels = np.asarray(seen, dtype=np.float32) * light
    if person:
        pixels[150:600, person : person + 130] = (60, 60, 75)
    pixels += np.random.default_rng(seed).normal(0, 2, pixels.shape)
    out = io.BytesIO()
    Image.fromarray(pixels.clip(0, 255).astype(np.uint8)).save(out, "JPEG", quality=80)
    return out.getvalue(), np.linalg.inv(back)


def moved_by(matrix, points):
    p = np.array([(x * 1280, y * 720, 1) for x, y in points]) @ matrix.T
    return p[:, :2] / p[:, 2:] / (1280, 720)


def nearest(points, wanted):
    """How far each corner that is still in the picture is from one that was found."""
    wanted = [(x, y) for x, y in wanted if 0 <= x <= 1 and y <= 1]
    assert len(wanted) >= 3
    return [min(np.hypot(px - x, py - y) for px, py in points) for x, y in wanted]


@pytest.mark.parametrize("angle", [{"yaw": 8}, {"yaw": -12, "pitch": 3}, {"yaw": 5, "roll": 12}, {"yaw": 6, "light": 0.7, "person": 900}])
def test_the_route_moves_with_the_floor(angle):
    content, matrix = turned(**angle)
    found = where_now(Scene(CLEAR), content, ROUTE)
    assert max(nearest(found, moved_by(matrix, ROUTE))) < 0.012  # share of the picture


def test_no_guess_for_another_room():
    other = ROOM.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    assert where_now(Scene(CLEAR), turned(5, image=other)[0], ROUTE) is None
    plain = io.BytesIO()
    Image.new("RGB", (1280, 720), (150, 140, 130)).save(plain, "JPEG")
    assert where_now(Scene(CLEAR), plain.getvalue(), ROUTE) is None


def test_no_guess_when_most_of_the_route_is_out_of_the_picture():
    assert where_now(Scene(CLEAR), turned(28)[0], [(0.2, 0.5), (0.4, 0.5), (0.4, 0.9), (0.2, 0.9)]) is None


def test_the_route_is_cut_at_the_edge_and_below_the_watermark():
    still = Movement(np.eye(3), 50.0, 100, 100, 50)
    shape = [(0.3, 0.05), (0.7, 0.05), (0.7, 0.9), (0.3, 0.9)]
    assert sorted(_move_route(still, shape)) == [(0.3, 0.12), (0.3, 0.9), (0.7, 0.12), (0.7, 0.9)]
    behind = Movement(np.diag([1.0, 1.0, -1.0]), 50.0, 100, 100, 50)
    assert _move_route(behind, shape) is None


def test_corners_on_a_straight_line_are_left_out():
    assert _fewer([(0, 0), (0.5, 0.001), (1, 0), (1, 1), (0, 1)]) == [(0, 0), (1, 0), (1, 1), (0, 1)]


def test_an_empty_picture_of_the_newest_view_is_chosen():
    pictures = {
        5: turned(8, person=300, seed=1)[0],  # someone is on the route in the newest one
        4: turned(8, seed=2)[0],
        3: turned(8, person=1000, seed=3)[0],
        2: turned(-9, seed=4)[0],  # an angle it had only for a moment
        1: b"not a picture",
    }
    taken_ms, points = suggest(CLEAR, ROUTE, [5, 4, 3, 2, 1], pictures.get)
    assert taken_ms == 4 and max(nearest(points, moved_by(turned(8)[1], ROUTE))) < 0.012


def test_night_pictures_are_not_suggested_for_a_daytime_route():
    assert suggest(CLEAR, ROUTE, [2], {2: picture(grey=True)}.get) is None
    assert suggest(CLEAR, ROUTE, [], {}.get) is None


# ── The address the page asks ──────────────────────────────────────────────


@pytest.fixture
def jane():
    home = Home()
    browser = home.link("jane")
    home.add_picture("jane", 1000, CLEAR)
    assert save(browser, points=ROUTE).status_code == 200
    browser.home = home
    return browser


def ask(browser, **query):
    return browser.get("/api/route/new-view", params={"camera": CAMERA, **query})


def test_the_page_gets_a_suggestion_and_saves_it(jane):
    content, matrix = turned(8)
    jane.home.add_picture("jane", 2000, CLEAR)  # the last one from the old angle
    jane.home.add_picture("jane", 3000, content)
    [route] = jane.home.store.list_routes("jane")
    jane.home.store.put_watch(RouteWatch("jane", CAMERA, route.version, 3000, checked_ms=2000, problem="moved", version=1), 0)
    found = ask(jane).json()
    assert found["taken_ms"] == 3000 and max(nearest(found["points"], moved_by(matrix, ROUTE))) < 0.012
    assert jane.home.store.list_routes("jane") == [route]  # asking changes nothing
    assert save(jane, taken_ms=3000, points=found["points"]).status_code == 200
    assert ask(jane, taken_ms=3000).json()["points"]  # and for a picture the resident chose


def test_no_suggestion_without_a_picture_that_fits(jane):
    assert ask(jane).json() == {"taken_ms": None, "points": None}  # no newer picture
    assert ask(jane, taken_ms=77).json() == {"taken_ms": 77, "points": None}
    jane.home.add_picture("jane", 2000)  # can't be read
    assert ask(jane).json()["points"] is None and ask(jane, taken_ms=2000).json()["points"] is None


def test_only_the_resident_can_ask(jane):
    assert ask(jane, route="other").status_code == 404
    assert ask(jane.home.browser()).status_code == 401
    assert ask(jane.home.link("joe")).status_code == 404
