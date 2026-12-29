"""The second opinion. The model itself is never called here: a stand-in answers."""

import io
import json
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from test_family import store  # noqa: F401  (the same tests on both stores)
from test_notification_pages import BASE
from test_notification_pages import Home as Site
from test_obstructions import ACCOUNT, BOX, CAMERA, CLEAR, MINUTE, SHINY, START, picture
from test_obstructions import Home as Watched

from clearpath.ai_check import AT_LEAST, Answer, BedrockChecker, NoAnswer, cut_out, read_answer, usable_model
from clearpath.alerts import news
from clearpath.obstructions import ASK_PER_DAY, DAY_MS, ObstructionFinder
from clearpath.reminders import Person, week
from clearpath.store import AiSettings
from clearpath.walking_routes import _status



def wooden_box() -> bytes:
    """A box with the color of the floor, all over."""
    image = Image.open(io.BytesIO(picture(boards=True)))
    ImageDraw.Draw(image).rectangle([560, 420, 740, 560], fill=(150, 98, 58))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=80)
    return out.getvalue()


class Model:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def ask(self, clear, new):
        self.asked.append((clear, new))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, Answer) else Answer(answer)


class Home(Watched):
    def __init__(self, *answers, on=True):
        super().__init__()
        self.model = Model(*answers)
        self.finder = ObstructionFinder(self.store, self.images, checker=lambda: self.model)
        if on:
            self.store.put_ai(AiSettings(ACCOUNT, on=True))

    def shiny(self):
        self.images.put_reference(ACCOUNT, CAMERA, START, SHINY)
        return self

    def box(self, *minutes, **look):
        for minute in minutes:
            self.see(minute, picture(BOX, **look))
        return self

    @property
    def watch(self):
        return self.store.get_watch(ACCOUNT, CAMERA)

    @property
    def news(self):
        return news(self.watch, 0)


def test_nothing_is_sent_until_the_resident_turns_it_on():
    home = Home("no", on=False).box(1, 8, 15)
    assert home.model.asked == [] and len(home.news) == 1
    home = Home("no")
    home.store.put_ai(AiSettings(ACCOUNT, on=False, version=1))
    assert home.box(1, 8, 15).model.asked == [] and len(home.news) == 1


def test_it_is_asked_once_when_something_is_flagged():
    home = Home(Answer("yes", "box")).box(1, 8)
    assert home.model.asked == []
    home.box(15, 20, 200)
    [([(clear, spot)], (new, box))] = home.model.asked
    assert clear == CLEAR and spot == pytest.approx(box, abs=0.03)
    [thing] = home.news
    assert thing.name == "box" and not thing.doubted
    settings = home.store.get_ai(ACCOUNT)
    assert (settings.used, settings.last_ok) == (1, True)


def test_a_doubted_thing_is_kept_in_history_and_nobody_is_told():
    home = Home("no").box(1, 8, 15)
    [thing], [finding] = home.flagged, home.store.list_findings(ACCOUNT)
    assert thing.doubted and finding.doubted and not finding.ended_ms and home.news == []
    [route] = home.store.list_routes(ACCOUNT)
    status = _status(route, home.watch, [])
    assert status["obstructions"] == [] and status["doubted"] == 1
    assert "Nothing was flagged" in week(home.store, Person(ACCOUNT), "UTC", finding.flagged_ms // 1000 + 60).headline
    home.see(30, picture())
    assert home.store.list_findings(ACCOUNT)[0].ended == "cleared"


def test_a_doubted_thing_is_asked_about_again_and_can_still_be_told():
    home = Home("no", "yes").box(1, 8, 15, 30)
    assert len(home.model.asked) == 1
    told_before = home.watch.last_ms
    home.box(80)
    assert len(home.model.asked) == 2 and len(news(home.watch, told_before)) == 1
    assert len(home.store.list_findings(ACCOUNT)) == 1 and not home.store.list_findings(ACCOUNT)[0].doubted


def test_it_stops_asking_after_three_answers():
    home = Home("no").box(1, 8, 15, 80, 150, 220, 290)
    assert len(home.model.asked) == 3 and home.news == []


@pytest.mark.parametrize("answer", ["unsure", NoAnswer("refusal"), TimeoutError()])
def test_without_a_clear_no_the_alert_goes_out(answer):
    home = Home(answer).box(1, 8, 15)
    assert len(home.news) == 1 and home.store.get_ai(ACCOUNT).last_ok is (answer == "unsure")


def test_turning_it_off_brings_doubted_things_back():
    home = Home("no").box(1, 8, 15)
    settings = home.store.get_ai(ACCOUNT)
    settings.on = False
    home.store.put_ai(settings)
    told_before = home.watch.last_ms
    home.box(90)
    assert len(home.model.asked) == 1 and len(news(home.watch, told_before)) == 1


def test_there_is_a_limit_for_each_day_and_for_time():
    home = Home("no")
    today = int(time.time() * 1000) // DAY_MS
    home.store.put_ai(AiSettings(ACCOUNT, on=True, day=today, used=ASK_PER_DAY, version=1))
    assert len(home.box(1, 8, 15).news) == 1 and home.model.asked == []
    home = Home("no").box(1, 8)
    content = picture(BOX)
    home.finder.check(ACCOUNT, CAMERA, START + 15 * MINUTE, content, seconds_left=lambda: 10)
    assert home.model.asked == [] and len(home.news) == 1


def test_saving_twice_does_not_ask_twice(monkeypatch):
    home = Home("yes").box(1, 8)
    real, tries = home.store.put_watch, []

    def put_watch(watch, expected_version):
        tries.append(1)
        return len(tries) > 1 and real(watch, expected_version)

    monkeypatch.setattr(home.store, "put_watch", put_watch)
    home.box(15)
    assert len(tries) == 2 and len(home.model.asked) == 1 and len(home.news) == 1


# ── Things the color of the floor, when glare in the clear picture is gone ──


def test_wood_on_wood_is_found_if_the_ai_sees_it():
    without, home = Home("yes", on=False).shiny(), Home(Answer("yes", "box")).shiny()
    for minute in (1, 8, 15):
        without.see(minute, wooden_box())
    assert without.flagged == [] and without.watch.things == []
    home.see(1, wooden_box())
    home.see(8, wooden_box())
    assert home.flagged == [] and home.model.asked == []
    for minute in (15, 20, 25):
        home.see(minute, wooden_box())
    [thing] = home.news
    assert thing.faint and thing.name == "box" and len(home.model.asked) == 1
    home.see(40, picture(boards=True, glare=True))
    assert home.flagged == [] and home.store.list_findings(ACCOUNT)[0].ended == "cleared"


def test_the_ai_says_when_something_faint_is_put_down_or_taken_away():
    """ClearPath can't tell the two apart by itself."""
    home = Home("no", "no", "yes", "unsure", "no").shiny()
    for minute in (1, 8, 15, 80):
        home.see(minute, picture(boards=True))
    assert len(home.model.asked) == 2 and home.flagged == []
    home.see(150, wooden_box())
    assert len(home.news) == 1
    home.see(220, wooden_box())
    assert len(home.news) == 1
    home.see(290, picture(boards=True))
    assert len(home.model.asked) == 5 and home.flagged == []
    [finding] = home.store.list_findings(ACCOUNT)
    assert finding.ended == "cleared" and not finding.doubted


def test_something_faint_is_forgotten_when_the_ai_is_turned_off():
    home = Home("yes").shiny()
    for minute in (1, 8, 15):
        home.see(minute, wooden_box())
    settings = home.store.get_ai(ACCOUNT)
    settings.on = False
    home.store.put_ai(settings)
    home.see(20, wooden_box())
    assert home.watch.things == []


@pytest.mark.parametrize("answer", ["no", "unsure", TimeoutError()])
def test_bare_floor_stays_quiet_unless_the_ai_is_sure(answer):
    home = Home(answer).shiny()
    for minute in (1, 8, 15, 20, 100, 200, 300, 400):
        home.see(minute, picture(boards=True))
    assert home.flagged == [] and home.store.list_findings(ACCOUNT) == []
    assert len(home.model.asked) == 5
    [route] = home.store.list_routes(ACCOUNT)
    assert _status(route, home.watch, [])["watching"] == 0


# ── What is sent, and what comes back ─────────────────────────────────────


def test_only_the_part_around_the_spot_is_sent():
    part = Image.open(io.BytesIO(cut_out(CLEAR, [0.9, 0.9, 1.0, 1.0])))
    assert part.size == (round(1280 * AT_LEAST), round(720 * AT_LEAST))
    assert not part.getexif()
    whole = Image.open(io.BytesIO(cut_out(CLEAR, [0.0, 0.0, 1.0, 1.0])))
    assert max(whole.size) == 900


@pytest.mark.parametrize("text", ["", "yes", '{"there": "maybe"}', '{"there": "no"', '["no"]', '{"there": ["no"]}'])
def test_words_we_did_not_ask_for_are_no_answer(text):
    with pytest.raises(NoAnswer):
        read_answer(text)


def test_reads_an_answer():
    assert read_answer('```json\n{"there": "yes", "what": "box"}\n```') == Answer("yes", "box")
    assert read_answer('{"there": "no", "what": "a <script>"}') == Answer("no", None)


class Bedrock:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def invoke_model(self, **call):
        self.calls.append(call)
        return {"body": io.BytesIO(json.dumps(self.reply).encode())}


def test_the_request_to_the_model():
    thinking = {"type": "thinking", "thinking": "", "signature": "x"}
    answer = {"type": "text", "text": '{"there": "no", "what": null}'}
    client = Bedrock({"stop_reason": "end_turn", "content": [thinking, answer]})
    model = BedrockChecker("us.anthropic.claude-haiku-5-5", client)
    assert model.ask([(CLEAR, [0.4, 0.4, 0.5, 0.5])], (CLEAR, [0.4, 0.4, 0.5, 0.5])) == Answer("no")
    [call] = client.calls
    body = json.loads(call["body"])
    assert call["modelId"] == "us.anthropic.claude-haiku-5-5" and body["output_config"] == {"effort": "low"}
    assert [part["type"] for part in body["messages"][0]["content"]] == ["text", "image", "text", "image"]
    assert ACCOUNT not in call["body"] and not {"temperature", "top_p", "top_k"} & body.keys()
    client.reply = {"stop_reason": "refusal", "content": []}
    with pytest.raises(NoAnswer):
        model.ask([], (CLEAR, [0.4, 0.4, 0.5, 0.5]))


def test_only_models_kept_in_the_united_states():
    assert usable_model("us.anthropic.claude-haiku-5-5")
    assert not usable_model("global.anthropic.claude-haiku-5-5") and not usable_model(None)


# ── The page ──────────────────────────────────────────────────────────────


def test_the_page_only_exists_with_a_model(store):  # noqa: F811
    jane = Site(store).resident()
    assert jane.get("/ai").status_code == 404 and 'href="/ai"' not in jane.get("/settings").text


def test_turning_it_on_and_off(store, monkeypatch):  # noqa: F811
    import test_notification_pages as pages

    real = pages.Deps
    monkeypatch.setattr(pages, "Deps", lambda *a, **k: real(*a, **k, ai=True))
    site = Site(store)
    jane = site.resident()
    assert 'href="/ai"' in jane.get("/settings").text and jane.get("/ai").status_code == 200
    assert jane.get("/api/ai").json() == {"on": False, "last_ms": None, "last_ok": False}
    assert jane.put("/api/ai", json={"on": True}).json()["on"] is True
    assert store.get_ai("jane").on and store.get_ai("jane").chosen_ms
    assert jane.put("/api/ai", json={"on": False}).json()["on"] is False and not store.get_ai("jane").on
    assert jane.put("/api/ai", content='{"on": true}', headers={"content-type": "text/plain"}).status_code == 415
    ann, _ = site.helper()
    assert ann.put("/api/ai", json={"on": True}).status_code == 401
    assert TestClient(site.app, base_url=BASE).get("/api/ai").status_code == 401
    store.delete_account("jane")
    assert store.get_ai("jane") is None or store.get_linked("jane")
