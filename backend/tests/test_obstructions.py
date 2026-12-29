"""Obstruction detection on drawn pictures: a wooden floor between two walls."""

import io
import json
import logging

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from clearpath import detection
from clearpath.capture import ImageCapture
from clearpath.detection import Picture, compare, route_mask, without_bare_floor
from clearpath.events import MemoryEventQueue
from clearpath.images import MemoryImageStore, image_key
from clearpath.obstructions import ObstructionFinder
from clearpath.store import MemoryStore, TokenRecord, WalkingRoute
from clearpath.worker import handle_event

ACCOUNT, CAMERA = "jane", "cam-1"
ROUTE = [(0.42, 0.45), (0.58, 0.45), (0.85, 0.98), (0.15, 0.98)]
MINUTE = 60_000
START = 1_800_000_000_000
BOX, SHOE, FAR_BOX = (420, 420, 560, 530), (500, 600, 600, 640), (610, 330, 680, 385)


def room() -> Image.Image:
    """Made once at 1280x720. Everything else is drawn on a copy."""
    rng = np.random.default_rng(1)
    image = Image.new("RGB", (1280, 720), (196, 190, 180))
    draw = ImageDraw.Draw(image)
    draw.polygon([(500, 290), (780, 290), (1280, 720), (0, 720)], fill=(150, 100, 60))
    for i in range(24):  # boards
        x, shade = i * 1280 / 24, int(rng.integers(-14, 14))
        top = 500 + i * 280 / 24
        draw.polygon(
            [(top, 290), (top + 280 / 24, 290), (x + 1280 / 24, 720), (x, 720)],
            fill=(150 + shade, 100 + shade, 60 + shade),
        )
    grain = Image.fromarray(rng.integers(0, 255, (720, 1280), dtype=np.uint8)).filter(ImageFilter.GaussianBlur(4))
    grain = (np.asarray(grain, dtype=np.float32) - 127) * 2  # the wood's own pattern
    image = Image.fromarray((np.asarray(image) + grain[..., None]).clip(0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(image)
    for _ in range(40):  # pictures and furniture, to line up with
        x, y = int(rng.integers(0, 1200)), int(rng.integers(90, 270))
        size = rng.integers((15, 10), (90, 50))
        draw.rectangle([x, y, x + int(size[0]), y + int(size[1])], fill=tuple(rng.integers(20, 235, 3).tolist()))
    for x, y in [(20, 330), (90, 420), (1090, 350), (1180, 450), (250, 310), (960, 310)]:
        draw.rectangle([x, y, x + 70, y + 60], fill=tuple(rng.integers(20, 235, 3).tolist()))
    return image


ROOM = room()


def with_boards() -> Image.Image:
    """The same room with clear gaps between short boards, like parquet."""
    lines = Image.new("L", (1280, 720), 0)
    draw = ImageDraw.Draw(lines)
    for i in range(1, 24):
        draw.line([(500 + i * 280 / 24, 290), (i * 1280 / 24, 720)], fill=255, width=3)
    for i, y in enumerate(range(310, 720, 24)):
        for x in range(i % 2 * 45, 1280, 90):
            draw.line([(x, y), (x + 45, y)], fill=255, width=3)
    floor = Image.new("L", lines.size, 0)
    ImageDraw.Draw(floor).polygon([(500, 290), (780, 290), (1280, 720), (0, 720)], fill=255)
    dark = np.asarray(lines, dtype=np.float32) * (np.asarray(floor) > 0) / 255 * 0.45
    return Image.fromarray((np.asarray(ROOM) * (1 - dark[..., None])).astype(np.uint8))


BOARDS = with_boards()
_y, _x = np.mgrid[0:720, 0:1280]
SHINE = (420 * np.exp(-(((_x - 680) / 130) ** 2) - ((_y - 520) / 110) ** 2))[..., None].astype(np.float32)


def picture(
    *things, color=(70, 95, 150), light=1.0, warm=1.0, shift=(0, 0), grey=False, person=None, shadow=None, boards=False, glare=False
) -> bytes:
    image = BOARDS.copy() if boards else ROOM.copy()
    draw = ImageDraw.Draw(image)
    for left, top, right, bottom in things:
        draw.rectangle([left, top, right, bottom], fill=color)
        draw.rectangle([left, top, right, top + (bottom - top) // 4], fill=(100, 130, 190))
    if person is not None:
        x, stride = person
        for leg in (x - stride, x + stride):
            draw.line([(x, 200), (leg, 470)], fill=(60, 60, 70), width=34)
            draw.ellipse([leg - 32, 455, leg + 32, 485], fill=(200, 150, 120))
    if shadow:
        mask = Image.new("L", image.size, 0)
        ImageDraw.Draw(mask).ellipse(shadow, fill=140)
        image.paste(Image.new("RGB", image.size), mask=mask.filter(ImageFilter.GaussianBlur(4)))
    image = image.transform(image.size, Image.Transform.AFFINE, (1, 0, -shift[0], 0, 1, -shift[1]))
    pixels = np.asarray(image, dtype=np.float32) * light * np.array([warm, 1, 1 / warm])
    if grey:
        pixels = np.repeat(pixels.mean(axis=2, keepdims=True), 3, axis=2)
    if glare:  # the floor shines: white light on top, too bright for the camera in the middle
        pixels += SHINE
    pixels += np.random.default_rng(int(light * 100) + shift[0]).normal(0, 2, pixels.shape)
    out = io.BytesIO()
    Image.fromarray(pixels.clip(0, 255).astype(np.uint8)).save(out, "JPEG", quality=80)
    return out.getvalue()


CLEAR = picture()


def look(content: bytes, reference: bytes = CLEAR):
    return compare(Picture(reference), Picture(content), route_mask(ROUTE))


# ── One picture against the approved one ──────────────────────────────────


@pytest.mark.parametrize("thing", [BOX, SHOE, FAR_BOX])
@pytest.mark.parametrize("change", [{}, {"light": 0.6}, {"warm": 1.15}, {"shift": (14, -8)}])
def test_finds_a_thing_on_the_route(thing, change):
    result = look(picture(thing, **change))
    [found] = result.objects
    dx, dy = change.get("shift", (0, 0))
    left, _, right, bottom = detection.box(found, result.shift)
    assert left * 1280 == pytest.approx(thing[0] + dx, abs=20) and right * 1280 == pytest.approx(thing[2] + dx, abs=20)
    assert bottom * 720 == pytest.approx(thing[3] + dy, abs=20)


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"light": 0.5},
        {"light": 1.25},
        {"warm": 1.2},
        {"shift": (-20, 10)},
        {"shadow": (430, 480, 700, 600)},
        {"shadow": (560, 330, 1000, 700), "light": 0.8},
    ],
)
def test_light_shadows_and_small_nudges_are_not_things(change):
    result = look(picture(**change))
    assert result.problem is None and result.objects == []


def test_a_chair_is_not_mistaken_for_light():
    """The floor shows between its legs."""
    legs = [(x, y, x + 14, y + 120) for x in (480, 640) for y in (420, 460)]
    assert len(look(picture((480, 410, 654, 424), *legs)).objects) == 1


def test_things_beside_the_route_or_barely_on_it_are_ignored():
    assert look(picture((20, 560, 130, 690))).objects == []
    assert look(picture((1080, 560, 1200, 700))).objects == []
    assert look(picture((640, 600, 652, 612))).objects == []  # tiny


@pytest.mark.parametrize(
    ("change", "problem"),
    [({"grey": True}, "night"), ({"light": 0.1}, "dark"), ({"shift": (130, 40)}, "moved")],
)
def test_says_when_pictures_cannot_be_compared(change, problem):
    assert look(picture(**change)).problem == problem


def test_a_different_view_counts_as_moved():
    other = Image.open(io.BytesIO(CLEAR)).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    out = io.BytesIO()
    other.save(out, "JPEG")
    assert look(out.getvalue()).problem == "moved"


SHINY = picture(boards=True, glare=True)


def look_without_glare(content: bytes, reference: bytes = SHINY):
    first, now, mask = Picture(reference), Picture(content), route_mask(ROUTE)
    return without_bare_floor(first, now, compare(first, now, mask), mask)


@pytest.mark.parametrize("change", [{}, {"light": 0.7}, {"warm": 1.1}])
def test_bare_boards_are_not_a_thing_when_glare_goes_away(change):
    """Jason's camera: the clear picture was taken with the door open, and then the door was closed."""
    bare = picture(boards=True, **change)
    assert look(bare, SHINY).objects  # what it looks like without the extra step
    result = look_without_glare(bare)
    assert result.objects == [] and result.bare is not None and result.bare.any()


@pytest.mark.parametrize("color", [(70, 95, 150), (225, 222, 215), (30, 30, 34)])
def test_a_thing_is_still_found_when_glare_goes_away(color):
    result = look_without_glare(picture((600, 440, 740, 560), color=color, boards=True))
    assert result.objects
    left, top, right, bottom = detection.box(max(result.objects, key=np.sum), result.shift)
    assert left * 1280 < 640 and right * 1280 > 700 and top * 720 < 480 and bottom * 720 > 520


def test_something_low_at_the_edge_of_the_picture_is_kept_when_glare_goes_away():
    result = look_without_glare(picture((330, 670, 480, 720), color=(30, 30, 34), boards=True))
    [thing] = result.objects
    assert detection.box(thing, result.shift)[0] * 1280 == pytest.approx(330, abs=20)


def test_the_glare_step_changes_nothing_in_the_same_light():
    first, now, mask = Picture(SHINY), Picture(picture(BOX, color=(150, 85, 40), boards=True, glare=True)), route_mask(ROUTE)
    result = compare(first, now, mask)
    assert without_bare_floor(first, now, result, mask) is result


def test_night_pictures_work_against_a_night_picture():
    result = look(picture(BOX, color=(40, 45, 60), grey=True), picture(grey=True))
    assert result.problem is None and len(result.objects) == 1


# ── Over time ─────────────────────────────────────────────────────────────


class Home:
    def __init__(self):
        self.store, self.images = MemoryStore(), MemoryImageStore()
        self.store.linked[ACCOUNT] = TokenRecord(ACCOUNT, "t", "r", 2**40, 0)
        self.finder = ObstructionFinder(self.store, self.images)
        self.images.put_reference(ACCOUNT, CAMERA, START, CLEAR)
        self.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, ROUTE, 1))

    def see(self, minute: float, content: bytes):
        taken_ms = START + int(minute * MINUTE)
        self.images.put(image_key(ACCOUNT, CAMERA, taken_ms), content)
        return self.finder.check(ACCOUNT, CAMERA, taken_ms, content)

    @property
    def things(self):
        return self.store.get_watch(ACCOUNT, CAMERA).things

    @property
    def flagged(self):
        return [t for t in self.things if t.flagged_ms]


@pytest.fixture
def home():
    return Home()


def test_flags_a_thing_only_after_several_pictures_over_time(home):
    home.see(1, picture(BOX))
    home.see(5, picture(BOX, light=0.7))
    assert home.flagged == [] and home.things[0].sightings == 2
    home.see(8, picture(BOX))
    assert home.flagged == []  # three pictures, but only 7 minutes
    home.see(400, picture(BOX, warm=1.1))  # hours later is fine
    [thing] = home.flagged
    assert (thing.first_ms, thing.seen_ms) == (START + MINUTE, START + 400 * MINUTE)


def test_a_burst_of_pictures_counts_once(home):
    for second in range(0, 50, 10):
        home.see(1 + second / 60, picture(BOX))
    assert home.things[0].sightings == 1
    home.see(20, picture(BOX))
    assert home.things[0].sightings == 2 and home.flagged == []


def test_people_walking_by_are_never_flagged(home):
    people = [(560, 30), (590, 70), (545, 15), (640, 50), (575, 60), (610, 25), (565, 80), (600, 5)]
    for i, person in enumerate(people):
        home.see(1 + i * 9, picture(person=person))
        assert home.flagged == []
    home.see(100, picture())
    assert home.things == []


def test_someone_in_front_does_not_reset_or_clear_a_thing(home):
    home.see(1, picture(BOX))
    home.see(6, picture(BOX))
    home.see(9, picture(BOX, person=(490, 25)))
    home.see(14, picture(BOX))
    assert len(home.flagged) == 1
    home.see(16, picture(BOX, person=(490, 25)))
    assert len(home.flagged) == 1


def test_clears_when_the_thing_is_gone_and_leaves_the_other(home):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX, FAR_BOX))
    assert len(home.flagged) == 2
    home.see(20, picture(FAR_BOX))
    [left] = home.flagged
    assert left.box[1] < 0.5
    home.see(25, picture())
    assert home.things == []


def test_moving_the_thing_starts_again(home):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    home.see(20, picture((700, 420, 840, 530)))
    assert home.flagged == [] and len(home.things) == 1 and home.things[0].sightings == 1


def test_pictures_that_cannot_be_compared_change_nothing(home):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    for minute, change in ((20, {"grey": True}), (21, {"shift": (130, 40)}), (22, {"shift": (130, 40)})):
        home.see(minute, picture(**change))
    watch = home.store.get_watch(ACCOUNT, CAMERA)
    assert (watch.problem, watch.problem_count, watch.checked_ms) == ("moved", 2, START + 15 * MINUTE)
    assert watch.problem_since_ms == START + 21 * MINUTE
    assert len(home.flagged) == 1
    home.see(30, picture())
    watch = home.store.get_watch(ACCOUNT, CAMERA)
    assert watch.problem is None and watch.problem_since_ms == 0 and watch.things == []


def test_repeated_and_late_pictures_are_skipped(home):
    home.see(5, picture(BOX))
    [again] = home.see(5, picture(BOX))  # only finishes what may have been cut off
    assert again.version == 1
    assert home.see(3, picture()) == []
    assert home.things[0].sightings == 1


def test_a_thing_outlives_its_expired_picture(home):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    home.images.images = {k: v for k, v in home.images.images.items() if k.startswith("reference/")}
    home.see(20_000, picture(BOX))
    assert len(home.things) == 1 and home.flagged[0].seen_ms == START + 20_000 * MINUTE


def test_a_new_route_forgets_what_was_found(home):
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, ROUTE, 2))
    home.see(20, picture(BOX))
    assert home.flagged == [] and home.things[0].sightings == 1


def test_another_approved_picture_explains_different_light(home):
    """A second approved picture covers what the first can't: here, a patch that looks like a thing."""
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX))
    home.images.put_reference(ACCOUNT, CAMERA, START + 15 * MINUTE, picture(BOX, shift=(6, 4)))
    home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, ROUTE, 2, also_clear=[START + 15 * MINUTE]))
    home.see(20, picture(BOX))
    assert home.things == []
    home.see(25, picture())
    assert home.things == []
    home.see(30, picture(BOX, SHOE))
    [thing] = home.things
    assert thing.box[1] * 720 == pytest.approx(SHOE[1], abs=20)


def test_a_false_alarm_about_bare_floor_goes_away_and_the_page_hears_why(home, monkeypatch):
    home.images.put_reference(ACCOUNT, CAMERA, START, SHINY)
    with monkeypatch.context() as before:
        before.setattr("clearpath.obstructions.without_bare_floor", lambda first, now, result, mask: result)
        for minute in (1, 8, 15):
            home.see(minute, picture(boards=True))
        assert home.flagged and not home.store.get_watch(ACCOUNT, CAMERA).glare_gone
    home.see(20, picture(boards=True))
    assert home.things == [] and home.store.get_watch(ACCOUNT, CAMERA).glare_gone
    assert all(f.ended_ms for f in home.store.list_findings(ACCOUNT))


def test_a_clear_picture_in_the_new_light_finds_even_wood_on_wood(home):
    home.images.put_reference(ACCOUNT, CAMERA, START, SHINY)
    home.images.put_reference(ACCOUNT, CAMERA, START + 1, picture(boards=True))
    home.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, ROUTE, 2, also_clear=[START + 1]))
    for minute in (1, 8, 15):
        home.see(minute, picture(BOX, color=(150, 85, 40), boards=True))
    assert len(home.flagged) == 1 and not home.store.get_watch(ACCOUNT, CAMERA).glare_gone


def test_two_workers_at_once_do_not_lose_an_update(home, monkeypatch):
    real, raced = home.store.put_watch, []

    def put_watch(watch, expected_version):
        if not raced:
            raced.append(True)
            home.see(5, picture(BOX))  # another worker finishes first
        return real(watch, expected_version)

    monkeypatch.setattr(home.store, "put_watch", put_watch)
    home.see(10, picture(BOX))
    assert home.things[0].sightings == 2 and home.store.get_watch(ACCOUNT, CAMERA).version == 2


def test_nothing_is_kept_after_removal(home, monkeypatch):
    home.store.linked.clear()
    assert home.see(1, picture(BOX)) == []
    assert home.store.watches == {} and home.store.routes == {}


def test_no_route_or_unreadable_picture_is_skipped(home):
    assert home.see(1, b"\xff\xd8\xffnot really") == []
    home.store.routes.clear()
    assert home.see(2, picture(BOX)) == []


# ── From the camera to the finder ─────────────────────────────────────────


def capture_with(finder, store, images):
    from clearpath.ring_client import RingClient

    def ring(request: httpx.Request) -> httpx.Response:
        if request.url.host == "media.example":
            headers = {"content-type": "image/jpeg", "x-media-timestamp": str(START + 5000)}
            return httpx.Response(200, content=picture(BOX), headers=headers)
        return httpx.Response(303, headers={"Location": "https://media.example/i"})

    client = RingClient("c", "s", "ua", httpx.Client(transport=httpx.MockTransport(ring)))
    return ImageCapture(store, client, images, now=lambda: START / 1000 + 10, finder=finder)


def test_capture_checks_the_route(home):
    key = capture_with(home.finder, home.store, home.images).after_motion(ACCOUNT, CAMERA, START)
    assert key in home.images.images and len(home.things) == 1
    json.dumps(home.things[0].box)


def test_a_failed_check_keeps_the_picture_and_is_tried_again(home, caplog):
    class Broken:
        def check(self, *_):
            raise RuntimeError("boom")

    capture = capture_with(Broken(), home.store, home.images)
    capture.queue = MemoryEventQueue()
    with caplog.at_level(logging.ERROR):
        assert capture.after_motion(ACCOUNT, CAMERA, START)
    assert "route check failed" in caplog.text
    [again] = capture.queue.events
    with pytest.raises(RuntimeError):  # so the queue keeps trying, and then sets it aside
        handle_event(again, home.store, capture)
    capture.finder = home.finder
    capture.images.put(image_key(ACCOUNT, CAMERA, START + 9), picture())
    again["data"]["attributes"]["taken_ms"] = START + 9
    handle_event(again, home.store, capture)
    assert home.store.get_watch(ACCOUNT, CAMERA).last_ms == START + 9
