"""Story alerts: what the ``urgent`` tag chooses, and everything that holds one back."""

import datetime as dt
import json

import pytest
from briefing import alerts, fetch, letter
from briefing.db import open_db
from fieldkit import notify, runs

from . import data

NOON = dt.datetime(2026, 1, 20, 12, 0, tzinfo=dt.timezone.utc)
HOUR, DAY = dt.timedelta(hours=1), dt.timedelta(days=1)


class Told:
    """The alerts sent, and what a send answers."""

    def __init__(self):
        self.sent, self.says = [], "sent"

    def __call__(self, _urls, title, body, link, *_a, **kw):
        self.sent.append((title, body, link, kw["open"]))
        return self.says


@pytest.fixture
def told(monkeypatch):
    fake = Told()
    monkeypatch.setattr(notify, "send", fake)
    return fake


@pytest.fixture
def on(settings):
    """Settings with somewhere to send an alert, and the database."""

    def build(**env):
        s = settings(APPRISE_URLS="json://invented.example", **env)
        return s, open_db(s.common.db_path)

    return build


def tag(db, n, at=NOON, kit="Widgetd 4", **more):
    """Story ``n``, stored and published an hour before ``at`` and tagged urgent."""
    sid = db.one("SELECT id FROM sources") or {"id": data.source(db)}
    fetch.store(db, sid["id"], data.entries(n + 1)[n:])
    item = db.one("SELECT MAX(id) AS id FROM items")["id"]
    when = (at - HOUR).strftime(runs.FORMAT)
    values = {"fetched": when, "published": when, "story": f"story {n}", "urgent": 1} | more
    for name, value in ({"kit": kit} | values).items():
        db.run(f"UPDATE items SET {name} = ? WHERE id = ?", value, item)
    return item


def test_an_urgent_story_is_told_once_and_opens_in_the_app(on, told):
    s, db = on(BRIEFING_PUBLIC_URL="https://briefing.example.test")
    item = tag(db, 0)
    assert alerts.run(db, s, NOON) == 1
    title, body, link, opens = told.sent[0]
    assert (title, body) == ("Widgetd 4: Story number 0", "Example News")
    assert link == f"https://briefing.example.test/items/{item}" and opens == f"items/{item}"
    assert alerts.run(db, s, NOON + HOUR) == alerts.run(db, s, NOON + 2 * DAY) == 0
    assert len(told.sent) == 1


@pytest.mark.parametrize(
    "more",
    [
        {"urgent": 0},
        {"kit": None},
        {"day": "2026-01-20"},  # the edition has it
        {"published": "2026-01-19 11:00:00"},  # old news
        {"published": "2026-03-01 09:00:00"},  # dated ahead by its feed
        {"published": None},  # its feed gives no date, so it may be any age
        {"fetched": "2026-01-19 23:00:00"},  # stored in the night, so the mail had it
    ],
)
def test_what_is_not_told(on, told, more):
    s, db = on()
    tag(db, 0, **more)
    assert alerts.run(db, s, NOON) == 0 and not told.sent


def test_nothing_is_told_at_night_nor_kept_for_the_morning(on, told):
    s, db = on()
    night = NOON.replace(hour=22)
    tag(db, 0, at=night)
    assert alerts.run(db, s, night) == 0
    assert alerts.run(db, s, night + 11 * HOUR + HOUR) == 0 and not told.sent


def test_one_a_day_and_the_days_flood_stays_in_the_mail(on, told):
    s, db = on()
    for n in range(6):
        tag(db, n, kit=f"Kit {n}")
    assert alerts.run(db, s, NOON) == 1
    assert alerts.run(db, s, NOON + 2 * HOUR) == 0
    later = NOON + DAY + HOUR
    tag(db, 6, at=later, kit="Kit 6")
    assert alerts.run(db, s, later) == 1 and len(told.sent) == 2


def test_one_product_rests_a_week_whatever_the_story_is_called(on, told):
    s, db = on(BRIEFING_STORY_ALERTS="5")
    tag(db, 0)
    tag(db, 1)
    assert alerts.run(db, s, NOON) == 1
    for n, after in ((2, 6 * DAY), (3, 7 * DAY + HOUR)):
        tag(db, n, at=NOON + after)
        alerts.run(db, s, NOON + after)
    assert [title for title, *_ in told.sent][1:] == ["Widgetd 4: Story number 3"]


def test_a_story_the_edition_carried_is_not_told_by_a_later_report(on, told):
    s, db = on()
    tag(db, 0, story="one flaw", day="2026-01-20", urgent=0)
    tag(db, 1, story="one flaw", kit="Router 7")
    assert alerts.run(db, s, NOON) == 0 and not told.sent


@pytest.mark.parametrize("urgent", [0, 1])
def test_a_story_the_edition_carried_is_told_once_when_it_becomes_exploited(on, told, urgent):
    s, db = on(BRIEFING_STORY_ALERTS="5")
    tag(db, 0, story="one flaw", day="2026-01-20", urgent=urgent, exploited=0)
    tag(db, 1, story="one flaw", exploited=1)
    assert alerts.run(db, s, NOON) == 1
    tag(db, 2, at=NOON + HOUR, story="one flaw", exploited=1)
    assert alerts.run(db, s, NOON + HOUR) == 0
    db.run("UPDATE items SET day = '2026-01-21' WHERE day IS NULL")
    for n, after in ((3, 2 * DAY), (4, 6 * DAY)):
        tag(db, n, at=NOON + after, story="one flaw", exploited=1)
        assert alerts.run(db, s, NOON + after) == 0
    assert [title for title, *_ in told.sent] == ["Widgetd 4: Story number 1"]


def test_a_story_told_as_critical_is_told_again_when_exploited(on, told):
    s, db = on()
    tag(db, 0, story="one flaw", exploited=0)
    assert alerts.run(db, s, NOON) == 1
    db.run("UPDATE items SET day = '2026-01-21'")
    tag(db, 1, at=NOON + HOUR, story="one flaw", exploited=1)
    assert alerts.run(db, s, NOON + HOUR) == 0  # the day's one alert is used
    tag(db, 2, at=NOON + DAY + HOUR, story="one flaw", exploited=1)
    assert alerts.run(db, s, NOON + DAY + HOUR) == 1 and len(told.sent) == 2


@pytest.mark.parametrize(
    "carried, later",
    [
        ({"exploited": 0}, {"exploited": 0}),  # critical then, and critical still
        ({"exploited": 1}, {"exploited": 1}),  # the edition said so
        ({"exploited": None}, {"exploited": 1}),  # urgent, from before exploited was stored
        ({"exploited": 0}, {"exploited": 1, "story": "other flaw"}),  # the kit entry rests
        ({"exploited": 0, "story": None}, {"exploited": 1, "story": None}),  # no key to go by
    ],
)
def test_a_carried_story_is_not_told_again_otherwise(on, told, carried, later):
    s, db = on()
    tag(db, 0, day="2026-01-20", **{"story": "one flaw"} | carried)
    tag(db, 1, **{"story": "one flaw"} | later)
    assert alerts.run(db, s, NOON) == 0 and not told.sent


def test_an_exploited_story_still_rests_for_another_alert_of_its_kit_entry(on, told):
    s, db = on(BRIEFING_STORY_ALERTS="5")
    tag(db, 0, story="one flaw", day="2026-01-20", urgent=0, exploited=0)
    db.run("INSERT INTO story_alerts (at, kit, story) VALUES (?, 'Widgetd 4', 'x')", str(NOON)[:19])
    tag(db, 1, story="one flaw", exploited=1)
    assert alerts.run(db, s, NOON) == 0 and not told.sent


FLAW = {"story": "widgetd command injection", "text": "Widgetd fixes CVE-2026-12345."}
USED = {"story": "widgetd injection exploited", "text": "cve\u20112026\u201112345 is under attack."}
MANY = " ".join(f"CVE-2026-{n}" for n in (12345, 20001, 20002, 20003))


def told_then(on, first, *later):
    """``first`` in the edition of the 20th, then each of ``later`` a day after the last; how many
    alerts each gave."""
    s, db = on(BRIEFING_STORY_ALERTS="5")
    tag(db, 0, day="2026-01-20", **{"exploited": 0} | first)
    sent = []
    for n, more in enumerate(later, 1):
        at = NOON + n * DAY
        tag(db, n, at=at, **{"exploited": 1} | more)
        sent.append(alerts.run(db, s, at))
        db.run("UPDATE items SET day = ? WHERE day IS NULL", (at + DAY).date().isoformat())
    return sent


def test_a_shared_cve_links_reports_with_different_story_keys(on, told):
    """Alerted as critical on day 1, in the edition, and called exploited on day 2."""
    s, db = on()
    tag(db, 0, exploited=0, **FLAW)
    assert alerts.run(db, s, NOON) == 1
    db.run("UPDATE items SET day = '2026-01-21'")
    later = NOON + DAY + HOUR
    tag(db, 1, at=later, exploited=1, **USED)
    assert alerts.run(db, s, later) == 1 and len(told.sent) == 2
    row = db.one("SELECT exploited, cves FROM story_alerts ORDER BY at DESC")
    assert (row["exploited"], row["cves"]) == (1, "2026-12345")


def test_an_alert_alone_is_enough_to_link_to(on, told):
    s, db = on(BRIEFING_STORY_ALERTS="5")
    tag(db, 0, exploited=0, **FLAW)
    assert alerts.run(db, s, NOON) == 1
    db.run("DELETE FROM sources")  # and its items
    tag(db, 1, at=NOON + HOUR, exploited=1, **USED)
    assert alerts.run(db, s, NOON + HOUR) == 1 and len(told.sent) == 2


def test_an_alert_of_an_item_from_before_the_update_counts_as_exploited(on, told):
    s, db = on(BRIEFING_STORY_ALERTS="5")
    tag(db, 0, exploited=None, **FLAW)
    assert alerts.run(db, s, NOON) == 1
    assert db.one("SELECT exploited FROM story_alerts")["exploited"] is None
    tag(db, 1, at=NOON + HOUR, exploited=1, **USED)  # before an edition carried the first
    assert alerts.run(db, s, NOON + HOUR) == 0 and len(told.sent) == 1


@pytest.mark.parametrize(
    "third",
    [
        {"story": "third name", "text": "More on CVE-2026-12345."},
        {"story": FLAW["story"]},  # no number: the first report links it to the alert
        {"story": USED["story"]},
        {"story": "fourth name"},  # nothing links it, and the product was just called exploited
    ],
)
def test_an_exploited_flaw_is_not_told_again_under_a_third_key(on, told, third):
    assert told_then(on, FLAW, USED, third, third) == [1, 0, 0] and len(told.sent) == 1


@pytest.mark.parametrize(
    "first, later",
    [
        (FLAW | {"text": MANY}, USED),  # the edition had a round-up
        (FLAW, USED | {"text": MANY}),  # the report is one
        (FLAW | {"text": MANY}, USED | {"text": MANY}),
        (FLAW, USED | {"text": "Attackers use it."}),  # no number: only the key could link them
        (FLAW, USED | {"text": "CVE-2026-1234 is used."}),
        (FLAW | {"exploited": 1}, USED),  # already called exploited
        (FLAW | {"exploited": None}, USED),  # urgent, from before exploited was stored
        (FLAW, USED | {"exploited": 0}),
    ],
)
def test_what_a_cve_does_not_make_an_alert_of(on, told, first, later):
    assert told_then(on, first, later) == [0] and not told.sent


def test_a_round_up_does_not_join_the_flaws_it_lists(on, told):
    other = {"story": "widgetd login flaw", "text": "CVE-2026-20001 is rated critical."}
    digest = {"story": "monthly fixes", "text": MANY, "exploited": 0}
    used = {"story": "widgetd login attacks", "text": "CVE-2026-20001 is being used."}
    # each flaw has its own alert: the second is not taken for the first
    assert told_then(on, FLAW, digest, other | {"exploited": 0}, USED, used) == [0, 0, 1, 1]
    assert len(told.sent) == 2


def test_a_round_up_that_says_exploited_holds_the_product_back(on, told):
    digest = {"story": "known exploited list", "text": MANY}
    assert told_then(on, FLAW, digest, USED) == [0, 0] and not told.sent


def test_a_cve_links_only_within_one_kit_entry(on, told):
    s, db = on()
    tag(db, 0, day="2026-01-20", exploited=0, kit="Router 7", **FLAW)
    tag(db, 1, day="2026-01-20", exploited=0, story="other flaw")  # so Widgetd 4 rests
    tag(db, 2, exploited=1, **USED)
    assert alerts.run(db, s, NOON) == 0 and not told.sent


def test_another_report_of_the_product_does_not_hold_the_exploited_one_back(on, told):
    s, db = on()
    tag(db, 0, day="2026-01-20", exploited=0, **FLAW)
    tag(db, 1, day="2026-01-20", exploited=0, story="widgetd patch now")  # names no number
    tag(db, 2, exploited=1, **USED)
    assert alerts.run(db, s, NOON) == len(told.sent) == 1


def test_a_held_report_does_not_hide_an_older_one_that_is_due(on, told):
    s, db = on()
    tag(db, 0, day="2026-01-20", exploited=0, story="other flaw")
    due = tag(db, 1, kit="Router 7", published="2026-01-20 09:00:00")
    tag(db, 2, exploited=1, story="no link")
    assert alerts.run(db, s, NOON) == 1 and told.sent[0][3] == f"items/{due}"


@pytest.mark.parametrize(
    "text, found",
    [
        ("CVE-2026-1234, cve-2026-1234 and Cve 2026-1234567.", {"2026-1234", "2026-1234567"}),
        ("CVE\u20112026\u20131234 CVE\u22122026\u22125678", {"2026-1234", "2026-5678"}),
        ("CVE-2026-123 CVE-26-1234 XCVE-2026-1234 CVE 2026 1234", set()),
        ("See CVE-2026-1234... and CVE-2026-5678\u2026", set()),  # cut short by the feed
        ("x" * 3986 + " CVE-2026-1234", set()),  # cut short when it was stored
        ("CVE-2026-0001 CVE-2026-0002 CVE-2026-0003", {f"2026-000{n}" for n in (1, 2, 3)}),
        (MANY, set()),
    ],
)
def test_the_cve_numbers_an_item_names(text, found):
    assert alerts.numbers("A title", text) == found


@pytest.mark.parametrize("day, sent", [("2026-01-14", 0), ("2026-01-13", 1)])
def test_a_product_the_edition_flagged_rests_under_any_story_key(on, told, day, sent):
    s, db = on()
    old = tag(db, 0, day=day)
    db.run("UPDATE items SET fetched = '2026-01-10 09:00:00' WHERE id = ?", old)
    tag(db, 1)
    assert alerts.run(db, s, NOON) == sent == len(told.sent)


def test_the_limits_outlive_the_source(on, told):
    s, db = on()
    tag(db, 0)
    assert alerts.run(db, s, NOON) == 1
    db.run("DELETE FROM sources")
    tag(db, 1, at=NOON + HOUR)
    assert alerts.run(db, s, NOON + HOUR) == 0
    tag(db, 2, at=NOON + 2 * DAY)  # the day is over, and the kit entry still rests
    assert alerts.run(db, s, NOON + 2 * DAY) == 0 and len(told.sent) == 1


def test_a_source_named_after_its_address_is_told_by_its_host(on, told):
    s, db = on()
    tag(db, 0)
    db.run("UPDATE sources SET title = 'https://feeds.example/u/SAMPLE/x.xml'")
    db.run("UPDATE items SET title = 'https://feeds.example/p?key=SAMPLE'")
    assert alerts.run(db, s, NOON) == 1
    assert told.sent[0][:2] == ("Widgetd 4: A new report", "feeds.example")


def test_one_a_phone_took_is_sent_though_a_channel_refused_it(on, told):
    s, db = on()
    tag(db, 0)
    told.says = type("Answer", (str,), {"took": True})("failed: refused")
    assert alerts.run(db, s, NOON) == 1 and db.one("SELECT alerted FROM items")["alerted"]


def test_a_failed_send_is_not_tried_again(on, told):
    s, db = on()
    tag(db, 0)
    told.says = "failed: push"
    assert alerts.run(db, s, NOON) == 0
    assert db.one("SELECT alerted FROM items")["alerted"] is None  # so its tag does not say so
    told.says = "sent"
    assert alerts.run(db, s, NOON + HOUR) == 0 and len(told.sent) == 1


def test_off_or_with_nobody_to_tell_nothing_is_marked(on, settings, told):
    s, db = on(BRIEFING_STORY_ALERTS="0")
    tag(db, 0)
    assert alerts.run(db, s, NOON) == 0
    assert alerts.run(db, settings(), NOON) == 0 and not told.sent
    push = {
        "APNS_PRIVATE_KEY": "k",
        "APNS_KEY_ID": "k",
        "APNS_TEAM_ID": "t",
        "APNS_TOPIC": "x.example",
    }
    assert (
        alerts.run(db, settings(**push), NOON) == 0
    )  # push is set up, and no phone has asked for it
    assert not told.sent and not db.all("SELECT * FROM story_alerts")


def test_a_fetch_tells_and_a_failure_to_tell_does_not_fail_it(on, monkeypatch):
    s, db = on(BRIEFING_LLM_URL="https://model.example")
    data.items(db, data.source(db), data.entries(1))
    asked = []

    def broken(*_a):
        asked.append(db.one("SELECT sorted_at FROM items")["sorted_at"])
        raise OSError("no")

    monkeypatch.setattr(alerts, "run", broken)
    reader = type("R", (), {"read": lambda *_: (None, None, None)})()
    answer = json.dumps({"items": [{"id": 1, "section": "ai"}]})
    run_id = fetch.run(db, s, reader=reader, sort_model=data.Model(answer))
    assert db.one("SELECT status FROM fetch_runs WHERE id = ?", run_id)["status"] == "success"
    assert len(asked) == 1 and asked[0]  # after the sorting that tags


def test_the_edition_says_which_one_was_sent(on):
    _, db = on()
    sent, held = tag(db, 0), tag(db, 1, kit="Router 7")
    db.run("INSERT INTO days (day, built_at) VALUES ('2026-01-20', '2026-01-20')")
    db.run("UPDATE items SET day = '2026-01-20'")
    db.run("UPDATE items SET alerted = '2026-01-20 12:00:00' WHERE id = ?", sent)
    # a newer report of the same product does not take the place of the one that was sent
    tag(db, 2, at=NOON + 3 * HOUR, day="2026-01-20")
    kit = {i["id"]: letter.flag(i) for i in letter.content(db, "2026-01-20")["kit"]}
    assert kit == {sent: "Alerted", held: "Would have alerted"}
