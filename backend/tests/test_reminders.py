"""The clock matters here, so every test says what time it is in New York."""

import time
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from clearpath import turns
from clearpath.emails import MemoryEmailSender
from clearpath.family import RESIDENT, change_task
from clearpath.push import MemoryPushSender, Result
from clearpath.reminders import Person, Reminders, week
from clearpath.store import (
    RESIDENT_ID,
    AlertSettings,
    Camera,
    Device,
    Finding,
    Member,
    MemoryStore,
    NotifySettings,
    RouteWatch,
    TokenRecord,
    WalkingRoute,
    WatchedThing,
)

NY = "America/New_York"
HOUR = 3600
BASE = "https://clearpath.example"
SHAPE = [(0.4, 0.5), (0.6, 0.5), (0.8, 0.9), (0.2, 0.9)]


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


class World:
    def __init__(self, monkeypatch):
        self.store, self.emails, self.push = MemoryStore(), MemoryEmailSender(), MemoryPushSender()
        self.monkeypatch = monkeypatch
        self.at(2027, 1, 6, 10)  # a Wednesday
        self.reminders = Reminders(self.store, self.emails, self.push, BASE, now=lambda: self.now)
        self.store.linked["jane"] = TokenRecord("jane", "a", "r", 0, 0)
        self.route = WalkingRoute("jane", "hall", 1, SHAPE, 1)
        self.store.put_route(self.route)

    def at(self, *when):
        self.now = int(datetime(*when, tzinfo=ZoneInfo(NY)).timestamp())
        self.monkeypatch.setattr(time, "time", lambda: self.now)  # findings expire by the real clock

    def member(self, name, **changes):
        n = len(self.store.members)
        member = Member("jane", name.lower(), name, "Jane", ["hall"], False, created_at=n, joined_at=1)
        self.store.add_member(replace(member, **changes))
        return name.lower()

    def phone(self, person=RESIDENT_ID, **choices):
        if person == RESIDENT_ID:
            self.store.put_session("jane", "s", 10**9)
        else:
            self.store.put_family_session("jane", person, f"s-{person}", 10**9)
        session = "s" if person == RESIDENT_ID else f"s-{person}"
        self.store.put_device(Device("jane", person, f"https://fcm.googleapis.com/{person}", "k", "a", session, 0))
        old = self.store.get_notify("jane", person) or NotifySettings("jane", person)
        assert self.store.put_notify(replace(old, **choices))

    def watch(self, *things, route=None, **changes):
        """The newest picture was taken now, and shows these."""
        route = route or self.route
        ms = self.now * 1000
        watch = RouteWatch("jane", route.camera, route.version, last_ms=ms, checked_ms=ms, route_id=route.route_id)
        watch = replace(watch, things=list(things), **changes)
        old = self.store.get_watch("jane", route.camera, route.route_id)
        watch.version = (old.version if old else 0) + 1
        assert self.store.put_watch(watch, expected_version=old.version if old else 0)
        for thing in things:
            if thing.flagged_ms:
                self.store.put_finding(
                    Finding(
                        "jane", watch.finding_id(thing), route.camera, thing.first_ms, thing.flagged_ms, thing.seen_ms,
                        thing.box, route_id=route.route_id,
                    )
                )
        return watch

    def thing(self, mask="m", flagged=True):
        ms = self.now * 1000
        return WatchedThing(mask, ms - 2 * HOUR * 1000, ms, ms, (0, 0), [0, 0, 1, 1], flagged_ms=ms if flagged else 0)

    def told(self):
        """Who has been notified since the last time this was asked."""
        people = [d.person for d, _ in self.push.sent]
        self.push.sent.clear()
        return people


# ── Alerts on phones ───────────────────────────────────────────────────────


def test_a_new_obstruction_reaches_the_phone_once(world):
    world.phone(alerts=True)
    watch = world.watch(world.thing())
    world.reminders.after_check(watch)
    [(_, note)] = world.push.sent
    assert note.title == "Possible obstruction on your walking route" and "about 2 hours" in note.body
    assert note.url == "/"
    world.reminders.after_check(watch)
    world.reminders.run()
    assert len(world.push.sent) == 1


def test_only_people_who_turned_it_on(world):
    world.phone(alerts=False)
    world.member("Ann")
    world.reminders.after_check(world.watch(world.thing()))
    assert world.told() == []


def test_an_earlier_alert_holds_back_the_next_only_for_minutes(world):
    world.phone(alerts=True)
    world.reminders.after_check(world.watch(world.thing()))
    [(_, first)] = world.push.sent
    assert world.told() == ["resident"]
    world.at(2027, 1, 6, 10, 5)
    world.reminders.after_check(world.watch(world.thing("other")))
    assert world.told() == []
    world.at(2027, 1, 6, 10, 15)
    world.reminders.run()
    [(_, second)] = world.push.sent
    assert second.tag != first.tag  # so the first stays on the screen
    world.reminders.run()
    assert world.told() == ["resident"]


def test_the_phone_hears_while_the_email_waits_for_its_day(world):
    # What happened on December 28: flagged at 9:33 PM, with an email the evening before at 11:05 PM.
    world.at(2026, 12, 27, 23, 5)
    sent_at = world.now
    world.store.put_alerts(AlertSettings("jane", "tok", email="j@example.com", enabled=True, last_sent_at=sent_at))
    world.phone(alerts=True, nights=True, alert_sent_at=sent_at)
    world.at(2026, 12, 28, 21, 33)
    world.reminders.after_check(world.watch(world.thing()))
    assert world.told() == ["resident"] and world.emails.sent == []
    world.at(2026, 12, 28, 23, 15)
    world.reminders.run()
    assert world.told() == [] and len(world.emails.sent) == 1


def test_the_log_says_why_a_notification_waits(world, caplog):
    caplog.set_level("INFO")
    world.phone(alerts=True)
    world.at(2027, 1, 6, 23)
    world.reminders.after_check(world.watch(world.thing()))
    assert world.told() == [] and "notification on hold: it's night there" in caplog.messages


def test_nights_are_quiet_and_the_alert_waits_until_morning(world):
    world.phone(alerts=True)
    world.at(2027, 1, 6, 23)
    world.reminders.after_check(world.watch(world.thing()))
    world.at(2027, 1, 7, 7, 45)
    world.reminders.run()
    assert world.told() == []
    world.at(2027, 1, 7, 8)
    world.reminders.run()
    assert world.told() == ["resident"]


def test_what_was_cleared_or_belongs_to_an_old_route_is_not_reported(world):
    world.phone(alerts=True)
    world.at(2027, 1, 6, 23)
    world.watch(world.thing())
    world.at(2027, 1, 7, 7)
    world.watch()
    world.at(2027, 1, 7, 8)
    world.reminders.run()
    assert world.told() == []
    world.watch(world.thing(), route_version="old")
    world.reminders.run()
    assert world.told() == []


def test_a_failed_alert_is_tried_again_and_a_removed_app_is_forgotten(world):
    world.phone(alerts=True)
    world.push.answer = Result.FAILED
    world.reminders.after_check(world.watch(world.thing()))
    assert world.store.get_notify("jane", RESIDENT_ID).alert_sent_at == 0
    world.push.answer = Result.SENT
    world.reminders.run()
    assert world.told() == ["resident"]
    world.push.answer = Result.GONE
    world.at(2027, 1, 7, 12)
    world.watch(world.thing("other"))
    world.reminders.run()
    assert world.store.list_devices("jane", RESIDENT_ID) == []


def test_family_only_hears_about_shared_cameras_and_names_the_place(world):
    stairs = WalkingRoute("jane", "stairs", 1, SHAPE, 1, created_ms=5)
    world.store.put_route(stairs)
    world.store.put_camera(Camera("jane", "stairs", "Stairs"))
    world.phone(world.member("Ann"), alerts=True)
    world.phone(world.member("Bob", cameras=["hall", "stairs"]), alerts=True)
    world.reminders.after_check(world.watch(world.thing(), route=stairs))
    [(device, note)] = world.push.sent
    assert device.person == "bob"
    assert note.title == "Possible obstruction at Jane's home" and "Where: Stairs." in note.body


# ── Taking turns ───────────────────────────────────────────────────────────


def three_helpers(world, hours=4):
    for name in ("Ann", "Bob", "Cat"):
        world.phone(world.member(name), alerts=True)
    world.store.put_notify(NotifySettings("jane", RESIDENT_ID, turn_hours=hours, turn_order=["bob", "ann"]))


def test_everyone_hears_at_once_unless_the_resident_chose_turns(world):
    three_helpers(world, hours=0)
    world.reminders.after_check(world.watch(world.thing()))
    assert world.told() == ["ann", "bob", "cat"]


def test_the_next_person_hears_when_nobody_helped(world):
    three_helpers(world)
    world.reminders.after_check(world.watch(world.thing()))
    assert world.told() == ["bob"]
    world.at(2027, 1, 6, 13, 45)
    world.reminders.run()
    assert world.told() == []
    world.at(2027, 1, 6, 14)
    world.reminders.run()
    [(device, note)] = world.push.sent
    assert device.person == "ann" and "Nobody has said they'll take care of it yet." in note.body
    world.told()
    world.at(2027, 1, 6, 18)
    world.reminders.run()
    assert world.told() == ["cat"]
    world.at(2027, 1, 6, 20)
    world.reminders.run()
    assert world.told() == []


def test_turns_stop_when_someone_takes_it_and_go_on_if_they_give_it_back(world):
    three_helpers(world)
    watch = world.watch(world.thing())
    world.reminders.after_check(watch)
    world.told()
    finding = world.store.list_findings("jane")[0]
    change_task(world.store, finding, "handle", "bob")
    world.at(2027, 1, 6, 15)
    world.reminders.run()
    assert world.told() == []
    change_task(world.store, finding, "release", "bob")
    world.reminders.run()
    assert world.told() == ["ann"]


def test_nights_do_not_use_up_a_turn(world):
    three_helpers(world)
    world.at(2027, 1, 6, 20)
    world.reminders.after_check(world.watch(world.thing()))
    assert world.told() == ["bob"]
    world.at(2027, 1, 7, 10, 45)  # 1 waking hour on Wednesday and 2:45 on Thursday
    world.reminders.run()
    assert world.told() == []
    world.at(2027, 1, 7, 11)
    world.reminders.run()
    assert world.told() == ["ann"]


def test_someone_without_alerts_is_skipped_and_email_takes_turns_too(world):
    world.member("Ann")  # never turned anything on
    world.member("Bob", email="bob@example.com", alert_confirmed="bob@example.com", alert_days=1, alert_key="k")
    world.member("Cat", email="cat@example.com", alert_confirmed="cat@example.com", alert_days=1, alert_key="k")
    world.store.put_notify(NotifySettings("jane", RESIDENT_ID, turn_hours=2))
    world.reminders.after_check(world.watch(world.thing()))
    assert [e.to for e in world.emails.sent] == ["bob@example.com"]
    world.at(2027, 1, 6, 12)
    world.reminders.run()
    assert [e.to for e in world.emails.sent] == ["bob@example.com", "cat@example.com"]
    assert "Nobody has said" in world.emails.sent[1].text


def test_waking_seconds_across_nights_and_clock_changes():
    def ts(*when):
        return int(datetime(*when, tzinfo=ZoneInfo(NY)).timestamp())

    assert turns.waking_seconds(ts(2027, 1, 6, 10), ts(2027, 1, 6, 12), NY) == 2 * HOUR
    assert turns.waking_seconds(ts(2027, 1, 6, 22), ts(2027, 1, 7, 7), NY) == 0
    assert turns.waking_seconds(ts(2027, 1, 6, 0), ts(2027, 1, 8, 0), NY) == 26 * HOUR
    assert turns.waking_seconds(ts(2027, 3, 13, 12), ts(2027, 3, 14, 12), NY) == 13 * HOUR
    assert turns.local(0, "Not/AZone").tzinfo.key == NY and not turns.is_zone("../etc/passwd") and not turns.is_zone("")


# ── Bedtime ────────────────────────────────────────────────────────────────


def bedtime(world, *when):
    world.at(*when)
    world.reminders.run()
    notes = [n for _, n in world.push.sent]
    world.push.sent.clear()
    return notes


def test_the_bedtime_check_comes_once_at_the_chosen_time(world):
    world.phone(bedtime=True, bedtime_at=21 * 60 + 30)
    world.at(2027, 1, 6, 19, 5)
    world.watch()
    assert bedtime(world, 2027, 1, 6, 21, 15) == []
    [note] = bedtime(world, 2027, 1, 6, 21, 30)
    assert note.title == "Nothing new was seen on the route" and "7:05 PM" in note.body and "worth a look" in note.body
    assert bedtime(world, 2027, 1, 6, 21, 45) == []
    assert len(bedtime(world, 2027, 1, 7, 21, 30)) == 1


def test_a_late_bedtime_check_is_dropped(world):
    world.phone(bedtime=True, bedtime_at=21 * 60)
    assert bedtime(world, 2027, 1, 6, 22, 45) == []


def test_the_bedtime_check_says_when_something_may_be_there(world):
    world.phone(bedtime=True)
    world.watch(world.thing())
    [note] = bedtime(world, 2027, 1, 6, 21)
    assert note.title == "Something may still be in the way"


def test_something_new_in_the_last_picture_is_never_called_clear(world):
    world.phone(bedtime=True)
    world.at(2027, 1, 6, 20)
    world.watch(world.thing(flagged=False))
    [note] = bedtime(world, 2027, 1, 6, 21)
    assert "something new" in note.body and "8:00 PM" in note.body


@pytest.mark.parametrize("case", ["never", "old", "moved", "one of two"])
def test_the_bedtime_check_admits_when_it_cannot_tell(world, case):
    world.phone(bedtime=True)
    if case == "old":
        world.watch()  # at 10 AM
    if case in ("moved", "one of two"):
        world.at(2027, 1, 6, 20)
        world.watch(problem="moved" if case == "moved" else None)
    if case == "one of two":
        world.store.put_route(WalkingRoute("jane", "stairs", 1, SHAPE, 1))
    [note] = bedtime(world, 2027, 1, 6, 21)
    assert note.title == "No recent picture of the route"


def test_family_is_not_told_when_the_camera_last_saw_movement(world):
    world.phone(world.member("Ann"), bedtime=True)
    world.at(2027, 1, 6, 19, 5)
    world.watch()
    [note] = bedtime(world, 2027, 1, 6, 21)
    assert "Jane's walking route" in note.body and "7:05" not in note.body


def test_bedtime_follows_each_persons_own_clock(world):
    world.phone(bedtime=True, zone="America/Los_Angeles")
    assert bedtime(world, 2027, 1, 6, 21) == []
    assert len(bedtime(world, 2027, 1, 7, 0)) == 1


# ── The weekly summary ─────────────────────────────────────────────────────


def confirmed(world, **changes):
    world.store.put_alerts(AlertSettings("jane", "secret", email="jane@example.com", enabled=True, **changes))


def busy_week(world):
    world.member("Ann")
    world.at(2027, 1, 8, 9)
    world.watch(world.thing())
    finding = world.store.list_findings("jane")[0]
    world.at(2027, 1, 8, 10)
    change_task(world.store, finding, "handle", "ann")
    world.at(2027, 1, 8, 11)
    world.store.end_finding("jane", finding.id, world.now * 1000, "cleared")
    world.watch()


def test_the_summary_goes_out_by_email_on_sunday_evening(world):
    busy_week(world)
    confirmed(world)
    world.store.put_notify(NotifySettings("jane", RESIDENT_ID, weekly=True))
    world.at(2027, 1, 10, 17, 45)
    world.reminders.run()
    assert world.emails.sent == []
    world.at(2027, 1, 10, 18)
    world.reminders.run()
    [email] = world.emails.sent
    assert "1 possible obstruction this week. It was clear again after about 2 hours." in email.text
    assert "Friday, 9:00 AM: clear again after about 2 hours. Ann offered to take care of it." in email.text
    assert "/weekly/stop?a=" in email.unsubscribe_url
    world.at(2027, 1, 11, 9)
    world.reminders.run()
    assert len(world.emails.sent) == 1
    world.at(2027, 1, 17, 18)
    world.reminders.run()
    assert len(world.emails.sent) == 2


def test_never_two_emails_on_one_day(world):
    confirmed(world)
    world.store.put_notify(NotifySettings("jane", RESIDENT_ID, weekly=True))
    world.at(2027, 1, 10, 12)
    world.reminders.after_check(world.watch(world.thing()))
    world.at(2027, 1, 10, 18)
    world.reminders.run()
    assert len(world.emails.sent) == 1  # the alert; the summary waits
    world.at(2027, 1, 11, 8)
    world.reminders.run()
    assert len(world.emails.sent) == 2
    world.at(2027, 1, 11, 13)
    watch = world.watch(world.thing("other"))
    world.reminders.after_check(watch)
    assert len(world.emails.sent) == 2  # and now the alert waits
    world.at(2027, 1, 12, 8)
    world.reminders.after_check(world.watch(replace(watch.things[0], seen_ms=world.now * 1000)))
    assert len(world.emails.sent) == 3


def test_without_an_address_the_summary_is_a_notification(world):
    world.phone(world.member("Ann"), weekly=True)
    world.at(2027, 1, 10, 18)
    world.watch()
    world.reminders.run()
    [(_, note)] = world.push.sent
    assert note.body == "Nothing was flagged this week." and note.url == "/shared/week?home=ann"


def test_a_week_without_pictures_is_not_called_quiet(world):
    assert "can't say" in week(world.store, Person("jane"), NY, world.now).headline


def test_the_summary_leaves_out_other_cameras_and_false_alarms(world):
    world.watch(world.thing())
    member = world.store.get_member("jane", world.member("Ann", cameras=["stairs"]))
    assert week(world.store, Person("jane", member), NY, world.now).items == []
    finding = world.store.list_findings("jane")[0]
    world.store.end_finding("jane", finding.id, world.now * 1000, "dismissed")
    assert week(world.store, Person("jane"), NY, world.now).headline == "Nothing was flagged this week."


def test_the_summary_names_helpers_from_the_readers_side(world):
    watch = world.watch(world.thing(), world.thing("two"))
    first, second = (watch.finding_id(t) for t in watch.things)
    world.member("Ann")
    world.now += 60
    change_task(world.store, world.store.get_finding("jane", first), "resolve", RESIDENT)
    change_task(world.store, world.store.get_finding("jane", second), "handle", "ann")
    mine = " ".join(week(world.store, Person("jane"), NY, world.now).items)
    anns = " ".join(week(world.store, Person("jane", world.store.get_member("jane", "ann")), NY, world.now).items)
    assert "You said it was moved." in mine and "Ann offered" in mine
    assert "Jane said it was moved." in anns and "You offered" in anns


# ── The timer ──────────────────────────────────────────────────────────────


def test_one_homes_trouble_does_not_stop_the_others(world, monkeypatch):
    world.store.linked = {"broken": TokenRecord("broken", "a", "r", 0, 0), **world.store.linked}
    world.phone(alerts=True)
    world.watch(world.thing())
    original = world.reminders.for_home
    monkeypatch.setattr(world.reminders, "for_home", lambda a: 1 / 0 if a == "broken" else original(a))
    assert world.reminders.run() == 2
    assert world.told() == ["resident"]


def test_the_timer_stops_before_it_is_cut_off(world):
    assert world.reminders.run(lambda: 5) == 0


def test_the_schedule_reaches_the_reminders(monkeypatch):
    from clearpath import handlers

    class Fake:
        def run(self, seconds_left):
            return 7

    monkeypatch.setattr(handlers, "_store", MemoryStore)
    monkeypatch.setattr(handlers, "_queue", lambda: None)
    monkeypatch.setattr(handlers, "_reminders", lambda: Fake())
    assert handlers.worker_handler({"clearpath": "reminders"}, None) == {"homes": 7}
    monkeypatch.setattr(handlers, "_reminders", lambda: None)
    assert handlers.worker_handler({"clearpath": "reminders"}, None) == {"homes": 0}


# ── The camera moved ───────────────────────────────────────────────────────


def moved(world, minutes=40, pictures=3, checked=None, **changes):
    ms = world.now * 1000
    changes = {"problem": "moved", "problem_count": pictures, "problem_since_ms": ms - minutes * 60_000, **changes}
    return world.watch(checked_ms=checked or ms - 2 * HOUR * 1000, **changes)


def test_the_resident_hears_once_that_the_camera_moved(world):
    world.phone()
    world.member("Ana")
    world.phone("ana", alerts=True)
    watch = moved(world)
    world.reminders.after_check(watch)
    [(device, note)] = world.push.sent
    assert device.person == RESIDENT_ID and note.title == "Your camera may have moved"
    assert note.url == "/routes#camera=hall&route=main&update=1".replace("main", watch.route_id)
    world.told()
    world.at(2027, 1, 8, 10)
    world.reminders.after_check(moved(world, checked=watch.checked_ms))
    world.reminders.run()
    assert world.told() == []
    # It was put back, checked, and moved again.
    world.reminders.after_check(moved(world, checked=watch.checked_ms + HOUR * 1000))
    assert world.told() == [RESIDENT_ID]


def test_the_view_must_be_different_for_a_while(world):
    world.phone()
    for changes in ({"minutes": 20}, {"pictures": 2}, {"problem": "night"}, {"problem": None}):
        world.reminders.after_check(moved(world, **changes))
    assert world.told() == []


def test_a_moved_camera_waits_until_morning_and_can_be_turned_off(world):
    world.phone()
    world.at(2027, 1, 6, 23)
    world.reminders.after_check(moved(world))
    assert world.told() == []
    world.at(2027, 1, 7, 8, 15)
    world.reminders.run()
    assert world.told() == [RESIDENT_ID]
    world.at(2027, 1, 9, 10)
    world.phone(moved=False)
    world.reminders.after_check(moved(world))
    assert world.told() == []


def test_a_moved_camera_message_that_failed_is_tried_again(world):
    world.phone()
    world.push.answer = Result.FAILED
    world.reminders.after_check(moved(world))
    world.push.answer = Result.SENT
    world.push.sent.clear()
    world.reminders.run()
    assert world.told() == [RESIDENT_ID]
