"""Naming things, "this was wrong", and habits."""

import base64
import io
import time

import boto3
import numpy as np
import pytest
from moto import mock_aws
from PIL import Image
from helpers import remove
from test_obstructions import ACCOUNT, BOX, CAMERA, CLEAR, MINUTE, ROUTE, SHOE, START, picture
from test_obstructions import Home as Watched
from test_walking_routes import Home as Linked

from clearpath import things
from clearpath.alerts import family_email, obstruction_email
from clearpath.learning import DAY_MS, MAX_LESSONS, alike, habits
from clearpath.naming import Look, object_namer
from clearpath.obstructions import ObstructionFinder
from clearpath.store import AlertSettings, DynamoStore, Finding, Lesson, Member, MemoryStore, WalkingRoute, WatchedThing

A, B, C = ([127, 0, 0, 5], [0, 127, 0, 5], [120, 30, 0, 5])


def pack(numbers) -> str:
    return base64.b64encode(bytes(n % 256 for n in numbers)).decode()


class Namer:
    """Says what it's told to, and counts."""

    def __init__(self, name="box", vector=A):
        self.name, self.vector, self.calls = name, pack(vector) if vector else "", 0

    def __call__(self):
        return self

    def look(self, content, box):
        self.calls += 1
        return Look(self.name, self.vector)


class Home(Watched, Linked):
    """A watched route, and a resident signed in to its pages."""

    def __init__(self):
        Linked.__init__(self)
        self.jane = self.link(ACCOUNT)
        self.namer = Namer()
        self.images.put_reference(ACCOUNT, CAMERA, START, CLEAR)
        self.store.put_route(WalkingRoute(ACCOUNT, CAMERA, START, ROUTE, 1))
        self.finder = ObstructionFinder(self.store, self.images, self.namer)

    def wrong(self, kind, finding=None, **more):
        finding = finding or self.found[0].id
        return self.jane.post("/api/mistake", json={"finding": finding, "kind": kind, **more})

    def see_all(self, minutes, *what, **how):
        for minute in minutes:
            self.see(minute, picture(*what, **how))

    @property
    def found(self):
        return self.store.list_findings(ACCOUNT)


@pytest.fixture
def home(monkeypatch):
    # The pictures are from START, so the history has to be read around then.
    monkeypatch.setattr("clearpath.store.time.time", lambda: START / 1000)
    return Home()


# ── Names ─────────────────────────────────────────────────────────────────


def draw(thing) -> bytes:
    colours = np.full((360, 640, 3), (168.0, 128.0, 92.0))
    if thing == "ball":  # shaded, so that it looks round
        y, x = np.mgrid[:360, :640]
        across, down = (x - 320) / 70, (y - 180) / 70
        towards = np.sqrt(np.clip(1 - across**2 - down**2, 0, 1))
        light = np.clip(0.35 + 0.75 * (0.7 * towards - 0.4 * across - 0.5 * down), 0, 1.2)
        colours = np.where((towards > 0)[..., None], light[..., None] * (205, 225, 50), colours)
    out = io.BytesIO()
    Image.fromarray(colours.clip(0, 255).astype("uint8")).save(out, "JPEG", quality=90)
    return out.getvalue()


def test_the_real_network_names_a_ball_and_not_an_empty_floor():
    namer, spot = object_namer(), [0.375, 0.3, 0.625, 0.72]
    ball, floor = namer.look(draw("ball"), spot), namer.look(draw(None), spot)
    assert ball.name == "ball" and floor.name is None
    assert len(base64.b64decode(ball.vector)) == 192
    assert alike(ball.vector, namer.look(draw("ball"), [0.385, 0.31, 0.635, 0.73]).vector) > 0.85
    assert alike(ball.vector, floor.vector) < 0.5
    assert namer.look(draw("ball"), [0, 0, 1, 1]) and namer.look(draw("ball"), [0.99, 0.99, 1, 1])  # at the edges


def test_every_name_can_be_said():
    assert set(object_namer().names) == set(things.THINGS)


def test_only_a_possible_obstruction_is_named_and_once(home):
    home.see_all((1, 8), BOX)
    assert home.namer.calls == 0
    home.see_all((15, 20, 25), BOX)
    assert home.namer.calls == 1
    [finding] = home.found
    assert (finding.name, finding.look) == ("box", pack(A))
    [route] = home.jane.get("/api/cameras").json()["cameras"][0]["routes"]
    assert route["status"]["obstructions"][0]["phrase"] == "a box"
    assert home.jane.get("/api/history").json()["findings"][0]["name"] == "box"


def test_when_unsure_it_tries_a_few_pictures_and_then_stops(home):
    home.namer.name = None
    home.see_all((1, 8, 15, 20, 25, 30, 35), BOX)
    assert home.namer.calls == 3 and home.found[0].name is None


def test_a_failed_name_does_not_lose_the_finding(home, caplog):
    home.namer.look = lambda *_: 1 / 0
    home.see_all((1, 8, 15), BOX)
    assert len(home.found) == 1 and "not named" in caplog.text


def test_messages_say_the_name_but_never_as_a_fact():
    thing = WatchedThing("m", START, START + 20 * MINUTE, 0, (0, 0), [0, 0, 1, 1], flagged_ms=1, name="laundry basket")
    member = Member(ACCOUNT, "m1", "Ann", "Jane", [CAMERA], False, 0, email="a@example.com", alert_days=1)
    settings = AlertSettings(ACCOUNT, "t", "j@example.com")
    ours, theirs = obstruction_email(settings, [thing], "https://x"), family_email(member, [thing], "https://x")
    assert ours.subject == "Possible obstruction on your walking route: laundry basket"
    assert theirs.subject == "Possible obstruction at Jane's home: laundry basket"
    for email in (ours, theirs):
        assert "It looks like a laundry basket." in email.text
        assert "ClearPath can be wrong about that." in email.text
    thing.name = None
    assert obstruction_email(settings, [thing], "https://x").subject == "Possible obstruction on your walking route"


# ── This was wrong ────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["nothing", "belongs"])
def test_it_stays_quiet_about_the_same_thing(home, kind):
    home.see_all((1, 8, 15), BOX)
    assert home.wrong(kind).json() == {"status": "saved", "remembered": True}
    assert home.found[0].ended == "dismissed" and home.flagged == []
    home.see_all((20, 30), BOX)  # still there
    home.see(40, picture())  # gone
    home.see_all((50, 60, 70), BOX)  # and back
    assert home.flagged == [] and len(home.found) == 1
    status = home.jane.get("/api/cameras").json()["cameras"][0]["routes"][0]["status"]
    assert status["obstructions"] == [] and status["watching"] == 0


def test_something_different_in_the_same_spot_is_still_found(home):
    home.see_all((1, 8, 15), BOX)
    home.wrong("belongs")
    home.see(20, picture())
    home.namer.vector = pack(B)
    home.see_all((30, 40, 50), BOX, color=(200, 40, 40))
    assert len(home.flagged) == 1


def test_the_same_look_somewhere_else_is_still_found(home):
    home.see_all((1, 8, 15), BOX)
    home.wrong("belongs")
    home.see(20, picture())
    home.see_all((30, 40, 50), SHOE)
    assert len(home.flagged) == 1


def test_a_spot_that_fooled_it_twice_needs_more_pictures(home):
    for start, look in ((1, A), (101, B)):
        home.namer.vector = pack(look)
        home.see_all((start, start + 7, start + 14), BOX)
        assert home.wrong("nothing").status_code == 200
        home.see(start + 20, picture())
    home.namer.vector = pack([0, 0, 127, 0])
    home.see_all((201, 210, 220, 230), BOX)
    assert home.flagged == []
    home.see_all((250, 265), BOX)
    assert len(home.flagged) == 1


def test_forgetting_a_lesson_brings_the_thing_back(home):
    home.see_all((1, 8, 15), BOX)
    home.wrong("belongs")
    [lesson] = home.jane.get("/api/learned").json()["lessons"]
    assert (lesson["kind"], lesson["name"]) == ("belongs", "box")
    assert home.jane.post("/api/learned/forget", json={"id": lesson["id"]}).status_code == 200
    home.see_all((20, 25), BOX)
    assert len(home.flagged) == 1 and home.jane.get("/api/learned").json()["lessons"] == []


def test_without_a_look_it_is_still_corrected_this_time(home):
    home.namer.vector = ""
    home.see_all((1, 8, 15), BOX)
    assert home.wrong("nothing").json()["remembered"] is False
    home.see(20, picture(BOX))
    assert home.flagged == []


def test_a_corrected_name_is_used_from_then_on(home):
    home.see_all((1, 8, 15), BOX)
    assert home.wrong("name", name="unicorn").status_code == 422
    assert home.wrong("name", name="suitcase").status_code == 200
    assert home.found[0].name == "suitcase" and home.flagged[0].name == "suitcase"
    home.see(20, picture(BOX))
    assert home.found[0].name == "suitcase" and len(home.flagged) == 1  # still on the list
    home.see(30, picture())
    home.namer.vector = pack(C)
    home.see_all((40, 50, 60), SHOE)
    assert home.flagged[0].name == "suitcase"
    home.wrong("name")  # not on the list of names
    assert home.flagged[0].name is None


def test_a_cleared_finding_can_be_marked_wrong_later(home):
    home.see_all((1, 8, 15), BOX)
    home.see(20, picture())
    assert home.found[0].ended == "cleared"
    home.wrong("nothing")
    assert home.found[0].ended == "dismissed"


def test_a_picture_checked_at_the_same_moment_cannot_undo_it(home, monkeypatch):
    home.see_all((1, 8, 15), BOX)
    real = home.store.put_watch
    monkeypatch.setattr(home.store, "put_watch", lambda *_, **__: False)  # the page loses every time
    home.wrong("nothing")
    monkeypatch.setattr(home.store, "put_watch", real)
    home.see(20, picture(BOX))
    assert home.flagged == [] and [f.ended for f in home.found] == ["dismissed"]


def test_only_the_resident_and_only_their_own(home):
    home.see_all((1, 8, 15), BOX)
    finding = home.found[0].id
    body = {"finding": finding, "kind": "nothing"}
    assert home.browser().post("/api/mistake", json=body).status_code == 401
    assert home.jane.post("/api/mistake", data=body).status_code == 415
    for path in ("/api/learned", "/api/habits", "/learned"):
        assert home.browser().get(path).status_code == 401
    monkey = Finding("bob", "1-x", CAMERA, 1, START, START, [0, 0, 1, 1])
    home.store.put_finding(monkey)
    assert home.wrong("nothing", "1-x").status_code == 404
    assert "This was wrong" in home.jane.get("/learned").text


def test_old_lessons_make_room(home):
    home.see_all((1, 8, 15), BOX)
    for i in range(MAX_LESSONS):
        home.store.put_lesson(Lesson(ACCOUNT, str(i), "name", i + 1))
    home.wrong("nothing")
    kept = {x.id for x in home.store.list_lessons(ACCOUNT)}
    assert len(kept) == MAX_LESSONS and "0" not in kept and f"spot-{home.found[0].id}" in kept


# ── Habits ────────────────────────────────────────────────────────────────


def finding(day, name=None, box=(0.4, 0.4, 0.5, 0.5), ended="cleared", hour=0):
    ms = START - int((day * 24 - hour) * 60 * MINUTE)
    return Finding(ACCOUNT, f"{ms}-{name}", CAMERA, ms, ms, ms, list(box), ms + 1, ended, name=name)


def test_a_habit_needs_separate_days():
    shoes = [finding(day, "shoes", box=(day / 100, 0.4, day / 100 + 0.05, 0.5)) for day in (1, 8, 15, 22)]
    [habit] = habits(shoes, [], START)
    assert habit.text.startswith("Shoes have been on your walking route 4 times in the last 30 days. Would a shoe rack")
    assert habits(shoes[:2], [], START) == []
    assert habits([finding(1, "shoes", hour=h) for h in (0, 2, 4, 6)], [], START) == []
    assert habits([finding(day, "shoes", ended="dismissed") for day in (1, 8, 15)], [], START) == []
    assert habits([finding(day, "walker") for day in (1, 8, 15)], [], START) == []


def test_unnamed_things_count_only_in_the_same_spot():
    here = [finding(day) for day in (1, 5, 9, 13)]
    assert [h.title for h in habits(here, [], START)] == ["The same spot, again"]
    apart = [finding(day, box=(day / 20, 0.4, day / 20 + 0.05, 0.5)) for day in (1, 5, 9, 13)]
    assert habits(apart, [], START) == []


def test_many_false_alarms_suggest_a_clear_picture():
    lessons = [Lesson(ACCOUNT, str(i), "nothing", START - i * DAY_MS) for i in range(3)]
    [habit] = habits([], lessons, START)
    assert habit.link == ("/routes", "Add a clear picture")


def test_a_tip_put_away_stays_away_until_it_happens_again(home):
    for day in (1, 8, 15):
        home.store.put_finding(finding(day, "shoes"))
    [tip] = home.jane.get("/api/habits").json()["habits"]
    assert home.jane.post("/api/habits/hide", json={"id": "spot-1"}).status_code == 422
    assert home.jane.post("/api/habits/hide", json={"id": tip["id"]}).status_code == 200
    assert home.jane.get("/api/habits").json()["habits"] == []
    assert home.jane.get("/api/learned").json()["lessons"] == []  # a tip isn't a mistake
    later = [finding(-day, "shoes") for day in (1, 3, 5)]
    assert len(habits(later, home.store.list_lessons(ACCOUNT), START + 6 * DAY_MS)) == 1


# ── Storage ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["memory", "dynamo"])
def test_store(kind, monkeypatch):
    for name, value in (("DEFAULT_REGION", "us-east-2"), ("ACCESS_KEY_ID", "x"), ("SECRET_ACCESS_KEY", "x")):
        monkeypatch.setenv(f"AWS_{name}", value)
    with mock_aws():
        store = MemoryStore()
        if kind == "dynamo":
            keys = [("PK", "HASH"), ("SK", "RANGE")]
            table = boto3.resource("dynamodb").create_table(
                TableName="t",
                KeySchema=[{"AttributeName": n, "KeyType": k} for n, k in keys],
                AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n, _ in keys],
                BillingMode="PAY_PER_REQUEST",
            )
            store = DynamoStore("t", table)
        lesson = Lesson("jane", "spot-1", "belongs", 5, CAMERA, [0.1, 0.2, 0.3, 0.4], pack(A), "rug")
        tip = Lesson("jane", "habit-1", "habit", 9)
        for one in (lesson, tip, Lesson("bob", "spot-1", "nothing", 1)):
            store.put_lesson(one)
        assert store.list_lessons("jane") == [tip, lesson]
        store.delete_lesson("jane", "habit-1")
        now = int(time.time() * 1000)
        found = Finding("jane", "1-a", CAMERA, now, now, now, [0.1, 0.2, 0.3, 0.4], name="box", look=pack(A))
        store.put_finding(found)
        assert store.get_finding("jane", "1-a") == found
        assert store.change_finding("jane", "1-a", name=None).name is None
        assert store.change_finding("jane", "gone", name="box") is None and len(store.list_findings("jane")) == 1
        remove(store, "jane")
        assert store.list_lessons("jane") == [] and len(store.list_lessons("bob")) == 1
