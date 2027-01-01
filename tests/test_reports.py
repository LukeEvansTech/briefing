"""The Reports page: each section's figures on a small invented database, and its empty words.
``tests/fixtures/phone/reports.json`` is the phone's exact answer to the same database. After a
deliberate change: ``FIXTURES=write python -m pytest tests/test_reports.py``, then Prettier."""

import datetime as dt
import itertools
import json
import os
from pathlib import Path

from briefing import reports
from briefing.db import open_db

from . import data

FIXTURE = Path(__file__).parent / "fixtures" / "phone" / "reports.json"
MON, TUE, WED = "2026-03-02", "2026-03-03", "2026-03-04"
NUMBER = itertools.count(1)


def items(db, source, n, **more):
    """``n`` invented items of a source, and their ids."""
    ids = []
    for k in itertools.islice(NUMBER, n):
        row = {"source_id": source, "guid": f"g{k}", "url": f"https://news.example/{k}"}
        row |= {"title": f"Story {k}", "fetched": f"{MON} 06:00:00"} | more
        marks = ", ".join("?" * len(row))
        ids.append(db.run(f"INSERT INTO items ({', '.join(row)}) VALUES ({marks})", *row.values()))
    return ids


def vote(db, item_id, verdict, at, reasons=""):
    db.run(
        "UPDATE items SET vote = ?, voted_at = ?, reasons = ? WHERE id = ?",
        verdict,
        at,
        reasons,
        item_id,
    )


def seed(db):
    """Seven invented sources and four editions, Sunday 1 to Wednesday 4 March 2026. Sunday's
    sources have been removed since."""
    names = ("Example News", "Widget Weekly", "Gadget Gazette", "Quiet Quarterly", "Tiny Feed")
    news, weekly, gazette, quiet, tiny, off, _unread = (
        data.source(db, name, f"https://{n}.example/feed")
        for n, name in enumerate((*names, "Off Feed", "Unread Feed"))
    )
    db.run("UPDATE sources SET enabled = 0 WHERE id = ?", off)
    a = items(db, news, 3, day=MON, pick=1, section="security")
    a += items(db, news, 2, day=MON, pick=1, section="ai")
    items(db, news, 15, day=MON)
    items(db, news, 4)  # read, and in no edition
    b = items(db, weekly, 20, day=TUE)
    g = items(db, gazette, 1, day=TUE, pick=1, section="ai")
    items(db, gazette, 24, day=TUE)
    d = items(db, quiet, 30, day=WED)
    items(db, tiny, 1, day=MON, pick=1)  # never sorted: it counts under Everything else
    items(db, tiny, 2, day=MON)  # too few items to judge the source
    items(db, off, 1, day=MON, pick=1, section="retro")
    items(db, off, 1, day=MON, pick=1, section="no such section")
    items(db, off, 18, day=MON)  # turned off: in neither list of sources
    # the week of 2 March: 2 Good of 5
    vote(db, a[0], "good", "2026-03-02 09:00:00")
    vote(db, a[1], "good", "2026-03-03 09:00:00")
    vote(db, a[2], "bad", "2026-03-08 23:59:59", "not interested")
    vote(db, b[0], "bad", "2026-03-04 09:00:00", "old news,not interested")
    vote(db, b[1], "bad", "2026-03-04 09:00:00")  # the phone allows a Bad with no reason
    # the week of 9 March: 5 Good of 6
    for item_id in b[2:7]:
        vote(db, item_id, "good", "2026-03-09 00:00:00")
    vote(db, b[7], "bad", "2026-03-15 12:00:00", "thin,a reason no longer offered")
    # the week of 16 March: 2 votes, too few for a share
    vote(db, d[0], "good", "2026-03-16 09:00:00")
    vote(db, d[1], "good", "2026-03-17 09:00:00")
    vote(db, d[2], "good", None)  # no time: a vote, in no week
    # one story two sources carried, and one with no story key
    db.run(
        "UPDATE items SET kit = 'Widgetd 4', story = 'widgetd-flaw' WHERE id IN (?, ?)", a[0], b[8]
    )
    db.run("UPDATE items SET kit = 'Widgetd 4' WHERE id = ?", d[5])
    db.run("UPDATE items SET kit = 'Gizmo OS', story = 'gizmo-update' WHERE id = ?", d[6])
    db.run("UPDATE items SET customer = 'Example Cloud', story = 'cloud-a' WHERE id = ?", a[3])
    db.run("UPDATE items SET customer = 'Example Cloud', story = 'cloud-b' WHERE id = ?", d[7])
    # a pick takes its story's tag from another report, and a story picked twice is one story
    db.run("UPDATE items SET story = 'gizmo-update' WHERE id = ?", a[4])
    db.run("UPDATE items SET story = 'cloud-a' WHERE id = ?", g[0])
    for day, state, counts in (
        (MON, "sent", {"items": 40, "stories": 30, "picks": 5, "unsorted": 0}),
        (TUE, "sent", {"items": 50, "stories": 44, "picks": 5}),
        (WED, "", {}),  # built and not mailed, its counts lost
        ("2026-03-01", "sent", {"items": 44, "stories": 37, "picks": 5}),  # its sources are gone
        ("2026-03-05", "", {"items": 900}),  # never mailed and with no items: no edition
    ):
        db.run(
            "INSERT INTO days (day, built_at, mail_state, mailed_at, counts) VALUES (?, ?, ?, ?, ?)",
            day,
            f"{day} 06:15:00",
            state,
            f"{day} 06:20:00" if state else None,
            json.dumps(counts),
        )


def built(db, tz="UTC"):
    with db.tx() as con:
        return reports.build(con, tz)


def section(db, title):
    return next(s for s in built(db) if s["title"] == title)


def drawn(one):
    """What a section has to draw, whatever its kind."""
    if one["kind"] == "trend":
        return [p for panel in one["panels"] for p in panel["points"]]
    return one["items"] if one["kind"] == "stats" else one["rows"]


def test_a_share_that_rounds_to_nothing_or_to_all_says_so():
    assert [reports.share(part, 558) for part in (0, 2, 3, 556, 558)] == [
        "0%",
        "under 1%",
        "1%",
        "over 99%",
        "100%",
    ]
    assert reports.share(0, 0) == ""


def test_the_tiles(db):
    seed(db)
    assert section(db, "So far")["items"] == [
        {"label": "Editions mailed", "value": "3", "note": "of 4 built"},
        {
            "label": "A typical edition",
            "value": "37 stories",
            "note": "from 44 items, with 5 picks",
        },
        {"label": "Items read", "value": "122", "note": "97% reached an edition"},
        {"label": "Sources with a pick", "value": "4 of 7", "note": "57%"},
        {"label": "Picks voted on", "value": "3 of 9", "note": "33%"},
        {"label": "Good votes", "value": "10 of 14", "note": "71%"},
    ]


def test_a_source_is_judged_on_its_items_in_editions(db):
    seed(db)
    one = section(db, "Sources that earn their place")
    assert one["rows"] == [
        {"label": "Example News", "value": 25.0, "text": "25% · 5 of 20", "share": 0.25},
        {"label": "Gadget Gazette", "value": 4.0, "text": "4% · 1 of 25", "share": 0.04},
    ]
    assert "Covers the 4 of 6 sources turned on with 20 or more such items." in one["note"]


def test_the_sources_with_the_fewest_picks_are_the_rest_largest_first(db, monkeypatch):
    seed(db)
    one = section(db, "Sources with the fewest picks")
    assert one["head"] == ["Source", "Items", "Picks", "Share"]
    assert one["rows"] == [["Quiet Quarterly", "30", "0", "0%"], ["Widget Weekly", "20", "0", "0%"]]
    monkeypatch.setattr(reports, "SHOWN", 1)  # each list is cut, and no source is in both
    assert [r["label"] for r in section(db, "Sources that earn their place")["rows"]] == [
        "Example News"
    ]
    assert section(db, "Sources with the fewest picks")["rows"] == [
        ["Quiet Quarterly", "30", "0", "0%"]
    ]


def test_good_votes_are_a_share_of_each_week_with_enough_votes(db):
    seed(db)
    one = section(db, "Good votes each week")
    (panel,) = one["panels"]
    assert [(p["at"], p["value"], p["label"]) for p in panel["points"]] == [
        ("2026-03-02", 40.0, "Week of 2 Mar 2026 · 40% · 2 of 5 votes"),
        ("2026-03-09", 83.0, "Week of 9 Mar 2026 · 83% · 5 of 6 votes"),
    ]
    assert panel["sentence"] == (
        "83% of votes were Good in the week of 9 Mar 2026 (5 of 6),"
        " against 40% over the 1 week shown before it (2 of 5)."
    )
    assert "fewer than 5 votes is left out" in one["note"]
    assert one["note"].endswith("Weeks shown: 2 of 3 with votes.")


def test_a_vote_is_in_the_week_of_its_day_in_the_apps_zone(db):
    seed(db)
    # Sunday night in UTC is already Monday 30 March in London, an hour ahead from that day
    late = items(db, 1, 5)
    for item_id in late:
        vote(db, item_id, "good", "2026-03-29 23:30:00")
    (panel,) = built(db, "Europe/London")[3]["panels"]
    assert [p["at"] for p in panel["points"]] == ["2026-03-02", "2026-03-09", "2026-03-30"]
    assert panel["sentence"] == (
        "100% of votes were Good in the week of 30 Mar 2026 (5 of 5),"
        " against 64% over the 2 weeks shown before it (7 of 11)."
    )
    (panel,) = built(db, "UTC")[3]["panels"]
    assert [p["at"] for p in panel["points"]] == ["2026-03-02", "2026-03-09", "2026-03-23"]


def test_one_week_of_votes_is_said_as_the_only_one(db):
    sid = data.source(db)
    for item_id in items(db, sid, 5):
        vote(db, item_id, "bad", "2026-03-04 09:00:00", "thin")
    (panel,) = built(db)[3]["panels"]
    assert panel["sentence"] == (
        "0% of votes were Good in the week of 2 Mar 2026 (0 of 5), the only week shown."
    )


def test_bad_votes_are_counted_under_each_reason_given(db):
    seed(db)
    one = section(db, "Why stories miss")
    assert [(r["label"], r["value"], r["text"]) for r in one["rows"]] == [
        ("Not interested", 2, "2 votes"),
        ("Old news", 1, "1 vote"),
        ("Thin", 1, "1 vote"),
    ]
    assert "3 of 4 Bad votes gave one" in one["note"]


def test_picks_are_counted_by_section(db):
    seed(db)
    one = section(db, "What the picks are about")
    assert [(r["label"], r["value"], r["text"]) for r in one["rows"]] == [
        ("Security", 3, "3 picks · 33%"),
        ("AI and coding agents", 3, "3 picks · 33%"),
        ("Everything else", 2, "2 picks · 22%"),  # one never sorted, one in a section since gone
        ("Retro gaming", 1, "1 pick · 11%"),
    ]
    assert "of all 9 picks" in one["note"]


def test_kit_and_customers_are_counted_in_stories(db, monkeypatch):
    seed(db)
    kit = section(db, "Your kit in the news")
    assert [(r["label"], r["value"], r["text"]) for r in kit["rows"]] == [
        ("Widgetd 4", 2, "2 stories · 1 picked"),  # three items, two of them one story
        ("Gizmo OS", 1, "1 story · 1 picked"),  # the pick is another source's report of it
    ]
    assert "Shows" not in kit["note"]
    customers = section(db, "Customer technology in the news")
    assert [(r["label"], r["text"]) for r in customers["rows"]] == [
        ("Example Cloud", "2 stories · 1 picked")  # one of them picked on two days
    ]
    monkeypatch.setattr(reports, "SHOWN", 1)
    kit = section(db, "Your kit in the news")
    assert [r["label"] for r in kit["rows"]] == ["Widgetd 4"]
    assert kit["note"].endswith("Shows the 1 of 2 entries with the most stories.")


def test_an_empty_database_says_so_in_every_section(made):
    c, db, _ = made
    sections = built(db)
    assert [drawn(one) for one in sections] == [[]] * 8
    page = c.get("/reports")
    assert page.status_code == 200
    for one in sections:
        assert one["empty"] != "Nothing to show yet." and one["empty"] in page.text


def test_an_edition_stays_mailed_after_a_resend_failed(db):
    items(db, data.source(db), 1, day=MON)
    db.run(  # delivered, then a resend by hand failed: it was still mailed
        "INSERT INTO days (day, built_at, mailed_at, mail_state) VALUES (?, ?, ?, ?)",
        MON,
        f"{MON} 06:15:00",
        f"{MON} 06:20:00",
        "failed: the relay refused it",
    )
    assert built(db)[0]["items"][0]["value"] == "1"
    db.run("DELETE FROM sources")  # and it is still an edition with its last item gone
    assert built(db)[0]["items"][0] == {
        "label": "Editions mailed",
        "value": "1",
        "note": "of 1 built",
    }


def test_a_delivery_time_from_before_a_rebuild_is_dropped_at_start(db):
    db.run(
        "INSERT INTO days (day, built_at, mailed_at) VALUES (?, ?, ?), (?, ?, ?)",
        *(MON, f"{MON} 09:00:00", f"{MON} 06:20:00"),  # built again after it was mailed
        *(TUE, f"{TUE} 06:15:00", f"{TUE} 06:20:00"),
    )
    again = open_db(db.path)
    assert [r["mailed_at"] for r in again.all("SELECT mailed_at FROM days ORDER BY day")] == [
        None,
        f"{TUE} 06:20:00",
    ]


def test_mailed_editions_are_still_told_when_every_source_is_gone(db):
    seed(db)
    db.run("DELETE FROM sources")  # and every item with them
    assert built(db)[0]["items"] == [
        {"label": "Editions mailed", "value": "3", "note": "of 3 built"},
        {
            "label": "A typical edition",
            "value": "37 stories",
            "note": "from 44 items, with 5 picks",
        },
        {"label": "Items read", "value": "0", "note": "none stored now"},
        {"label": "Sources with a pick", "value": "0", "note": "no sources"},
        {"label": "Picks voted on", "value": "0", "note": "no picks yet"},
        {"label": "Good votes", "value": "0", "note": "no votes yet"},
    ]


def test_sources_that_share_a_title_keep_their_number(db):
    for n in (1, 2):
        sid = data.source(db, "Example News", f"https://{n}.example/feed")
        items(db, sid, reports.ENOUGH, day=MON, pick=n - 1)
    assert [r["label"] for r in built(db)[1]["rows"]] == ["Example News (#2)"]
    assert [row[0] for row in built(db)[2]["rows"]] == ["Example News (#1)"]


def test_sources_with_nothing_in_an_edition_are_not_an_error(db):
    data.source(db)
    items(db, 1, 2)  # read, never ranked, never voted on
    sections = built(db)
    assert [len(drawn(one)) for one in sections] == [6, 0, 0, 0, 0, 0, 0, 0]
    assert sections[0]["items"][1] == {
        "label": "A typical edition",
        "value": "none",
        "note": "no edition built yet",
    }
    assert sections[0]["items"][4] == {
        "label": "Picks voted on",
        "value": "0",
        "note": "no picks yet",
    }
    db.run("INSERT INTO days (day, built_at) VALUES (?, ?)", MON, f"{MON} 06:15:00")
    db.run("UPDATE items SET day = ?", MON)  # an edition whose counts were never written
    assert built(db)[0]["items"][:2] == [
        {"label": "Editions mailed", "value": "0", "note": "of 1 built"},
        {"label": "A typical edition", "value": "none", "note": "its counts were not kept"},
    ]


def test_the_page_has_its_tab_and_the_phone_is_sent_the_same_sections(made):
    c, db, _ = made
    seed(db)
    page = c.get("/reports")
    assert page.status_code == 200
    assert page.text.index('href="/profile"') < page.text.index('href="/reports"')
    assert page.text.index('href="/reports"') < page.text.index('href="/runs"')
    marked = page.text[page.text.index('aria-current="page"') - 80 :][:200]
    assert "/reports" in marked
    assert "25% · 5 of 20" in page.text and "Weeks shown: 2 of 3 with votes." in page.text
    sent = c.get("/api/v1/reports").json()
    assert dt.datetime.fromisoformat(sent.pop("generated"))
    assert sent == {"sections": built(db)}
    if os.environ.get("FIXTURES") == "write":
        wrote = {"generated": "2026-01-02T08:00:00Z"} | sent
        FIXTURE.write_text(json.dumps(wrote, indent=2) + "\n", encoding="utf-8")
    # compared as values: the file is laid out by the formatter
    assert sent["sections"] == json.loads(FIXTURE.read_text(encoding="utf-8"))["sections"]
