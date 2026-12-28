"""Spanish, and whatever languages come after it."""

import importlib.util
import re
from dataclasses import replace
from pathlib import Path

import pytest
from test_alerts import Home as EmailHome
from test_reminders import World
from test_walking_routes import CAMERA, Home, save

from helpers import press

from clearpath.emails import NOT_MEDICAL
from clearpath.i18n import COOKIE, LANGUAGES, language_of, pick_language, speaking, t
from clearpath.places import Places
from clearpath.reminders import Person, week
from clearpath.store import RESIDENT_ID, Camera, Finding
from clearpath.things import THINGS, looks_like
from clearpath.turns import clock

_spec = importlib.util.spec_from_file_location("words", Path(__file__).parents[2] / "scripts" / "words.py")
words = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(words)

OTHERS = [language for language in LANGUAGES if language != "en"]
SPANISH = {"Accept-Language": "es-US,es;q=0.9,en;q=0.5"}


@pytest.fixture
def home():
    return Home()


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


# ── The words ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("language", OTHERS)
def test_every_text_is_translated_and_nothing_is_left_over(language):
    file = words.read(language)["words"]
    texts = words.used()
    assert [x for x in texts if not file.get(x)] == [], f"run: python scripts/words.py {language}"
    assert [x for x in file if x not in texts] == [], f"run: python scripts/words.py {language}"


@pytest.mark.parametrize("language", OTHERS)
def test_translations_keep_the_same_tags_and_names(language):
    def names(text):  # {thing} and {Thing} are the same thing, with a small or a big first letter
        return {name.lower() for name in re.findall(r"\{\w+\}", text)}

    for text, translation in words.read(language)["words"].items():
        assert names(text) == names(translation), text
        assert sorted(re.findall(r"<[^>]*>", text)) == sorted(re.findall(r"<[^>]*>", translation)), text


def test_the_words_script_finds_texts_everywhere():
    texts = words.used()
    assert "Sign in" in texts and NOT_MEDICAL in texts  # Python
    assert "Mark the walking route" in texts  # a template
    assert "Drag across the picture to compare it with your clear route." in texts  # a script
    assert "Your route is saved" in texts  # brackets in pages.py
    assert set(THINGS) <= set(texts) and {thing.phrase for thing in THINGS.values()} <= set(texts)


def test_spanish_grammar():
    with speaking("es"):
        assert t("today at {time}", time="1:05 p. m.") == "hoy a la 1:05 p. m."
        assert t("today at {time}", time="11:05 p. m.") == "hoy a las 11:05 p. m."
        assert t("Last checked {when}.", when="hoy a las 7:05 p. m.") == "Última revisión: hoy a las 7:05 p. m."
        assert looks_like("shoes") == "Parecen zapatos." and looks_like("box") == "Parece una caja."
        assert clock(1_800_000_000, "America/New_York").endswith(" a. m.")
    assert looks_like("box") == "It looks like a box."


# ── Which language ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("cookie", "accept", "expected"),
    [
        ("", "", "en"),
        ("", "es-US,es;q=0.9,en;q=0.8", "es"),
        ("", "en-US,en;q=0.9,es;q=0.8", "en"),
        ("", "en;q=0.3, es-MX;q=0.7", "es"),
        ("", "fr-CA,fr;q=0.9", "en"),
        ("", "es;q=0,*;q=nonsense,;;", "en"),
        ("en", "es", "en"),
        ("es", "en", "es"),
        ("../x", "es", "es"),
    ],
)
def test_picking_a_language(cookie, accept, expected):
    assert pick_language(cookie, accept) == expected


def test_pages_follow_the_browser_until_a_language_is_picked(home):
    browser = home.browser()
    page = browser.get("/", headers=SPANISH).text
    assert '<html lang="es"' in page and "Un camino despejado en casa" in page and ">English</button>" in page
    english = browser.get("/").text
    assert '<html lang="en"' in english and ">Español</button>" in english

    saved = browser.post("/language", data={"language": "es", "back": "/install?x=1"}, follow_redirects=False)
    assert saved.headers["location"] == "/install?x=1"
    assert "Ponga ClearPath en su teléfono" in browser.get("/install").text
    assert browser.post("/language", data={"language": "xx"}, follow_redirects=False).headers.get("set-cookie") is None


@pytest.mark.parametrize("back", ["https://evil.example", "//evil.example", "/\\evil.example", "evil", ""])
def test_the_language_button_never_leads_to_another_website(home, back):
    res = home.browser().post("/language", data={"language": "es", "back": back}, follow_redirects=False)
    assert res.headers["location"] == "/"


def test_no_page_shows_a_marker_or_english(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    save(jane)
    paths = ["/", "/routes", "/history", "/settings", "/alerts", "/notifications", "/family", "/learned", "/display"]
    paths += ["/install", "/account/delete", "/setup", "/setup/done", "/device-code", "/week", "/code", "/join", "/shared", "/ring/link"]
    english = [x for x in words.used() if len(x) > 14 and "{" not in x and "<" not in x]
    for language in LANGUAGES:
        jane.cookies.set(COOKIE, language)
        for path in paths:
            page = jane.get(path).text
            assert "[[" not in page and "]]" not in page, path
            if language != "en":
                file = words.read(language)["words"]
                assert [x for x in english if f">{x}<" in page and file[x] != x] == [], path


def test_errors_are_translated_too(home):
    jane = home.link("jane")
    res = jane.post("/api/route/remove", json={"camera": "nowhere"}, headers=SPANISH)
    assert res.json()["detail"] == "Esta ruta ya no existe. Vuelva a cargar la página para ver sus rutas."


# ── Messages, which have no browser to ask ────────────────────────────────


def test_the_language_is_kept_for_messages(home):
    jane = home.link("jane")
    jane.get("/", headers=SPANISH)
    assert language_of(home.store, "jane", RESIDENT_ID) == "es"
    jane.get("/")  # another device, in English: doesn't change it by itself
    assert language_of(home.store, "jane", RESIDENT_ID) == "es"
    jane.post("/language", data={"language": "en"})
    assert language_of(home.store, "jane", RESIDENT_ID) == "en"


def test_a_new_device_starts_in_the_same_language(home):
    jane = home.link("jane")
    jane.post("/language", data={"language": "es"})
    code = re.search(r'class="code">([\w-]+)<', jane.post("/device-code").text)[1]
    phone = home.browser()
    press(phone, "/code", {"code": code})
    assert '<html lang="es"' in phone.get("/").text


def test_each_person_gets_messages_in_their_own_language(world):
    world.phone(alerts=True, language="es")
    ann = world.member("Ann")
    world.phone(ann, alerts=True)
    thing = replace(world.thing(), name="laundry basket")
    world.reminders.after_check(world.watch(thing))
    notes = {device.person: note for device, note in world.push.sent}
    assert notes[RESIDENT_ID].title == "Posible obstáculo en su ruta de paso"
    assert notes[RESIDENT_ID].body == "Hay algo nuevo en el mismo lugar desde hace unas 2 horas. Parece un cesto de ropa."
    assert notes[ann].title == "Possible obstruction at Jane's home" and "laundry basket" in notes[ann].body


def test_the_bedtime_check_and_the_week_in_spanish(world):
    world.phone(bedtime=True, bedtime_at=21 * 60, language="es")
    world.at(2027, 1, 6, 21, 5)
    world.watch()
    world.reminders.run()
    [(_, note)] = world.push.sent
    assert note.title == "No se vio nada nuevo en la ruta"
    assert note.body.startswith("Así se veía su ruta de paso en la foto útil más reciente, de las 9:05 p. m. ClearPath")

    ms = world.now * 1000
    done = Finding("jane", "f", "hall", ms - 9_000_000, ms - 7_200_000, ms, [0, 0, 1, 1], ended_ms=ms, ended="cleared", name="box")
    world.store.put_finding(done)
    with speaking("es"):
        summary = week(world.store, Person("jane"), "America/New_York", world.now)
    assert summary.headline == "1 posible obstáculo esta semana. Se despejó después de unas 2 horas."
    assert summary.items == ["Miércoles, 7:05 p. m.: caja, se despejó después de unas 2 horas."]


def test_names_we_made_up_are_shown_in_each_language(world):
    world.store.put_camera(Camera("jane", "hall", "Camera 1"))
    world.store.put_camera(Camera("jane", "porch", "Porch"))
    places = Places(world.store, "jane")
    with speaking("es"):
        assert places.camera("hall") == "Cámara 1" and places.camera("porch") == "Porch"
        assert places.route("hall", world.route.route_id) == "Ruta de paso"
        assert places.new_route("hall") == "Route 2"  # stored in English
    assert places.camera("hall") == "Camera 1"


def test_a_typed_name_cant_repeat_one_that_is_shown_translated(home):
    jane = home.link("jane")
    home.add_picture("jane", 1000)
    assert save(jane).status_code == save(jane, route="new").status_code == 200
    shown = jane.get("/api/cameras", headers=SPANISH).json()["cameras"][0]["routes"]
    assert [r["name"] for r in shown] == ["Ruta de paso", "Ruta 2"]
    body = {"camera": CAMERA, "route": shown[0]["id"], "name": "Ruta 2"}
    assert jane.post("/api/route/name", json=body, headers=SPANISH).status_code == 409


def test_emails_say_which_language_they_are_in():
    home = EmailHome()
    jane = home.browser("jane")
    jane.post("/alerts/address", data={"email": "jane@example.com"}, headers=SPANISH)
    email = home.emails.sent[-1]
    assert "es su código de ClearPath" in email.subject and '<html lang="es">' in email.html
    assert "no es un dispositivo médico" in email.text
