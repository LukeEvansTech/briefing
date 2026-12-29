"""Pages, forms and the host guard."""

import json
import os
import re
import sqlite3
from dataclasses import replace
from html import unescape
from pathlib import Path

import pytest
from briefing import copies, edition, letter, reader, sources, view, votes
from briefing.db import EDITION, FETCH
from fieldkit import bookmarks, verdict

from . import data
from .conftest import HOST

ORIGIN = {"Origin": f"https://{HOST}"}
FIXTURES = Path(__file__).parent / "fixtures" / "phone"


def built(db, settings):
    sid = data.source(db, "Example News")
    ids = data.items(db, sid, data.entries(3))
    db.run("UPDATE items SET sorted_at = fetched, section = 'ai'")

    def answer(p):
        if p.startswith("TASK: rank"):
            return json.dumps(
                {"ranked": [{"id": i, "score": 90 - i, "why": f"Why {i}."} for i in ids]}
            )
        return json.dumps({"summary": "A summary."})

    edition.run(db, settings, mail=False, model=data.Model(answer), read=lambda _u: "")
    return sid, ids


def test_pages_answer(made):
    c, db, s = made
    built(db, s)
    day = db.one("SELECT day FROM days")["day"]
    for path in (
        "/",
        "/days",
        f"/days/{day}",
        f"/days/{day}?picks=1&section=ai",
        "/sources",
        "/profile",
        "/runs",
        "/runs/editions",
        "/notifications",
        "/search?q=story",
        "/health",
        "/metrics",
        "/api/v1/status",
        "/api/v1/runs",
    ):
        r = c.get(path)
        assert r.status_code == 200, path
    assert "Story number 0" in c.get("/").text
    assert 'aria-label="Reading Example News" aria-pressed="true"' in c.get("/sources").text
    assert c.get("/days/2001-01-01", headers={"Accept": "text/html"}).status_code == 404
    assert "briefing_items_total 3" in c.get("/metrics").text
    assert "fieldkit_run_in_progress 0" in c.get("/metrics").text  # the series every app shares
    assert "Fetch now" in c.get("/runs").text


def test_host_guard(made):
    c, _db, _s = made
    assert c.get("/", headers={"Host": "elsewhere.example"}).status_code == 400
    assert c.get("/health", headers={"Host": "elsewhere.example"}).status_code == 200


def test_closed_by_default(settings):
    from briefing.db import open_db
    from briefing.web import create_app
    from fastapi.testclient import TestClient

    s = settings()
    c = TestClient(create_app(s, open_db(s.common.db_path)), base_url=f"https://{HOST}")
    assert c.get("/").status_code == 400


def test_cross_site_write_refused(made):
    c, db, s = made
    _, ids = built(db, s)
    r = c.post(
        f"/items/{ids[0]}/vote",
        data={"rating": "good", "version": 1},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403
    assert db.one("SELECT vote FROM items WHERE id = ?", ids[0])["vote"] is None


def test_vote_form_and_stale_form(made):
    c, db, s = made
    _, ids = built(db, s)
    v = db.one("SELECT version FROM items WHERE id = ?", ids[0])["version"]
    r = c.post(
        f"/items/{ids[0]}/vote",
        data={"rating": "good", "version": v, "back": "/"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == f"/?note=saved#item-{ids[0]}"
    assert 'aria-pressed="true"' in c.get("/").text
    r = c.post(
        f"/items/{ids[0]}/vote",
        data={"rating": "bad", "version": v, "back": "https://evil.example/"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert r.headers["location"].startswith("/?note=stale")
    assert db.one("SELECT vote FROM items WHERE id = ?", ids[0])["vote"] == "good"


def test_profile_save_and_stale(made):
    c, db, _s = made
    r = c.post(
        "/profile/kit",
        data={"value": "Widgetd 4\r\nExample Router", "version": 1},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert "note=saved" in r.headers["location"]
    r = c.post(
        "/profile/kit",
        data={"value": "Other", "version": 1},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert "note=stale" in r.headers["location"]
    assert db.get("kit", {})["text"] == "Widgetd 4\nExample Router"


def test_source_add_edit_delete(made, monkeypatch):
    c, db, _s = made
    from briefing import fetch

    monkeypatch.setattr(fetch.Reader, "read", lambda self, src: (data.entries(1), None, None))
    r = c.post(
        "/sources",
        data={
            "kind": "rss",
            "title": "Feed",
            "url": "https://feed.example/rss?key=k",
            "section": "ai",
            "limit": "5",
        },
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = c.get("/sources").text
    assert "https://feed.example/rss" in page and "key=k" not in page
    row = db.one("SELECT * FROM sources")
    r = c.post(
        f"/sources/{row['id']}/edit",
        data={"section": "home", "limit": 7, "version": row["version"]},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert "note=saved" in r.headers["location"]
    r = c.post(
        f"/sources/{row['id']}/enabled",
        data={"enabled": 0, "version": row["version"]},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert "note=stale" in r.headers["location"]
    assert db.one("SELECT enabled FROM sources")["enabled"] == 1
    v = db.one("SELECT version FROM sources")["version"]
    c.post(f"/sources/{row['id']}/delete", data={"version": v}, headers=ORIGIN)
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0


def test_unreadable_source_not_added(made, monkeypatch):
    c, db, _s = made
    from briefing import fetch
    from briefing.feeds import FeedError

    def fails(self, src):
        raise FeedError("HTTP 404")

    monkeypatch.setattr(fetch.Reader, "read", fails)
    r = c.post(
        "/sources",
        data={"kind": "rss", "url": "https://feed.example/rss", "section": "ai"},
        headers=ORIGIN,
    )
    assert "It could not be read: HTTP 404." in r.text
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0


def test_change_writes_only_changed_fields(db):
    sid = data.source(db)
    row = db.one("SELECT * FROM sources WHERE id = ?", sid)
    assert sources.change(db, sid, row["version"], {"section": row["section"]}) == "unchanged"
    assert db.one("SELECT version FROM sources")["version"] == row["version"]


def test_seed_twice(db, tmp_path):
    seed = tmp_path / "seed.json"
    seed.write_text(
        json.dumps(
            {
                "profile": "An invented reader.",
                "kit": ["Widgetd 4"],
                "customer": ["Cloud Suite"],
                "sources": [
                    {
                        "kind": "rss",
                        "title": "One",
                        "url": "https://one.example/feed",
                        "section": "ai",
                    },
                    {
                        "kind": "reddit",
                        "title": "Sub",
                        "url": "r/example",
                        "section": "home",
                        "limit": 3,
                    },
                    {"kind": "rss", "title": "Bad", "url": "ftp://bad.example", "section": "ai"},
                ],
            }
        )
    )
    said = sources.seed(db, seed)
    assert "One: added" in said and any(s.startswith("skipped") for s in said)
    db.run("UPDATE sources SET enabled = 0, score = 4 WHERE title = 'One'")
    db.run("UPDATE kv SET value = json_object('text', 'Mine', 'version', 9) WHERE key = 'profile'")
    said = sources.seed(db, seed)
    assert "profile: kept (already written)" in said and "One: unchanged" in said
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 2
    one = db.one("SELECT * FROM sources WHERE title = 'One'")
    assert one["enabled"] == 0 and one["score"] == 4
    assert db.get("profile", {})["text"] == "Mine"
    sources.seed(db, seed, replace=True)
    assert db.get("profile", {})["text"] == "An invented reader."


def test_a_deleted_source_id_is_never_reused(made):
    c, db, _s = made
    old = data.source(db, "Old", "https://old.example/feed")
    v = db.one("SELECT version FROM sources WHERE id = ?", old)["version"]
    sources.delete(db, old, v)
    new = data.source(db, "New", "https://new.example/feed")
    assert new != old
    r = c.post(
        f"/sources/{old}/delete", data={"version": v}, headers=ORIGIN, follow_redirects=False
    )
    assert "note=stale" in r.headers["location"]
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 1


def test_a_deleted_item_id_is_never_reused(db):
    sid = data.source(db)
    first = data.items(db, sid, data.entries(1))[-1]
    db.run("DELETE FROM items WHERE id = ?", first)
    assert data.items(db, sid, data.entries(1, prefix="Again"))[-1] != first


def test_sources_count_the_last_day_and_week(made):
    c, db, _s = made
    sid = data.source(db, "Flooding")
    ids = data.items(db, sid, data.entries(3))
    db.run("UPDATE items SET fetched = datetime('now', '-3 days') WHERE id = ?", ids[0])
    row = next(r for r in view.sources(db, {}) if r["id"] == sid)
    assert (row["today"], row["week"]) == (2, 3)
    assert "Last 24 hours" in c.get("/sources").text


def test_a_bad_port_is_refused_and_never_breaks_the_page():
    assert sources.shown("https://news.example:invalid/feed") == ""
    try:
        sources.clean("rss", "", "https://news.example:invalid/feed", "other", 10)
    except ValueError:
        pass
    else:
        raise AssertionError("a bad port was accepted")


def test_an_add_that_loses_a_race_says_already_listed(db):
    fields = sources.clean("rss", "One", "https://race.example/feed", "other", 5)

    def check(_f):  # another add lands while this one reads the feed
        sources.add(db, dict(fields))

    try:
        sources.add(db, fields, check)
    except ValueError as e:
        assert "already listed" in str(e)
    else:
        raise AssertionError("a second copy was accepted")


def test_a_feed_that_needs_a_sign_in_is_refused_and_never_echoed(made):
    c, db, _ = made
    form = {"kind": "rss", "url": "https://user:hunter2@news.example/rss", "section": "other"}
    got = c.post("/sources", data={**form, "limit": "5"}, headers=ORIGIN)
    assert "Feeds that need a sign-in are not supported." in got.text
    assert "hunter2" not in got.text
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0
    assert sources.shown("https://user:hunter2@news.example/rss") == "https://news.example/rss"


def test_an_item_link_lands_on_its_page_of_the_day(made):
    c, db, _ = made
    sid = data.source(db)
    for n in range(3):  # three reads: one read keeps at most 60
        data.items(db, sid, data.entries(40, prefix=f"R{n}"))
    db.run("UPDATE items SET day = '2026-12-10', section = 'ai'")
    db.run(
        "INSERT INTO days (day, built_at, counts, mail_state) VALUES ('2026-12-10', '2026-12-10 06:30:00', '{}', '')"
    )
    last = db.one("SELECT MAX(id) AS n FROM items")["n"]
    r = c.get(f"/days/2026-12-10?item={last}", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/days/2026-12-10?page=3#item-{last}"
    assert f'href="/days/2026-12-10?item={last}"' in c.get("/search?q=number").text


def test_a_search_index_made_after_items_holds_them(settings):
    from briefing.db import open_db

    s = settings()
    db = open_db(s.common.db_path)
    with db.tx() as c:  # a database from before the index existed
        c.executescript(
            "DROP TRIGGER items_fts_add; DROP TRIGGER items_fts_del; DROP TRIGGER items_fts_upd;"
            " DROP TABLE items_fts;"
        )
    sid = data.source(db)
    data.items(db, sid, data.entries(3))
    db = open_db(s.common.db_path)
    assert view.search(db, "number", 1)["pg"].total == 3
    assert sources.delete(db, sid, 1) == "deleted"


def without_index(db):
    with db.tx() as c:  # a database from before the index existed
        c.executescript(
            "DROP TRIGGER items_fts_add; DROP TRIGGER items_fts_del; DROP TRIGGER items_fts_upd;"
            " DROP TABLE items_fts; DELETE FROM kv WHERE key = 'search_index_filled';"
        )


def test_an_index_an_older_version_never_filled_is_filled_once(settings):
    from briefing import db as store

    path = settings().common.db_path
    db = store.open_db(path)
    without_index(db)
    sid = data.source(db)
    data.items(db, sid, data.entries(1, prefix="Older"))
    with db.tx() as c:  # it stopped after making the index and before filling it
        for statement in store.FTS:
            c.execute(statement)
    data.items(db, sid, data.entries(1, prefix="Newer"))
    assert view.search(db, "number", 1)["pg"].total == 2  # not trusted, so read without it
    for _ in range(2):
        db = store.open_db(path)
        assert store.has_fts(db)
        found = view.search(db, "number", 1)
        assert found["pg"].total == 2
        assert {i["title"] for i in found["items"]} == {"Older number 0", "Newer number 0"}


def test_an_interrupted_first_fill_leaves_nothing_and_the_next_start_does_it(settings, monkeypatch):
    from briefing import db as store

    path = settings().common.db_path
    db = store.open_db(path)
    without_index(db)
    sid = data.source(db)
    data.items(db, sid, data.entries(1, prefix="Older"))
    with monkeypatch.context() as m:
        m.setattr(store, "FTS_FILL", "INSERT INTO nowhere VALUES (1)")
        with pytest.raises(sqlite3.OperationalError):  # a fault is not taken for a missing FTS5
            store.open_db(path)
    assert db.all("SELECT name FROM sqlite_master WHERE name LIKE 'items_fts%'") == []
    data.items(db, sid, data.entries(1, prefix="Newer"))
    for _ in range(2):
        db = store.open_db(path)
        assert store.has_fts(db) and view.search(db, "number", 1)["pg"].total == 2


def test_an_sqlite_without_fts5_still_opens_and_searches(settings, monkeypatch):
    from briefing import db as store

    path = settings().common.db_path
    without_index(store.open_db(path))
    monkeypatch.setattr(store, "FTS", (store.FTS[0].replace("fts5", "fts_absent"),))
    db = store.open_db(path)
    assert not store.has_fts(db)
    data.items(db, data.source(db), data.entries(2))
    assert view.search(db, "number", 1)["pg"].total == 2


def test_a_malformed_address_shows_the_form_with_its_error(made):
    c, db, _ = made
    form = {"kind": "rss", "url": "https://[news.example/feed", "section": "other", "limit": "5"}
    got = c.post("/sources", data=form, headers=ORIGIN)
    assert got.status_code == 200 and "starts with https://" in got.text
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0


def test_a_refused_address_is_echoed_without_its_query(made, monkeypatch):
    from briefing import fetch
    from briefing.feeds import FeedError

    c, db, _ = made

    def refuse(self, src):
        raise FeedError("HTTP 500")

    monkeypatch.setattr(fetch.Reader, "read", refuse)
    form = {
        "kind": "rss",
        "url": "https://feeds.example/rss?key=TOKEN",
        "section": "other",
        "limit": "5",
    }
    got = c.post("/sources", data=form, headers=ORIGIN)
    assert "TOKEN" not in got.text and "key=" not in got.text
    assert 'value="https://feeds.example/rss"' in got.text
    assert "the part after ? was taken out" in got.text
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0


def test_an_address_typed_under_reddit_is_echoed_without_its_sign_in(made):
    c, db, _ = made
    form = {
        "kind": "reddit",
        "url": "https://someone:hunter2@feeds.example/rss?key=TOKEN",
        "section": "other",
        "limit": "5",
    }
    got = c.post("/sources", data=form, headers=ORIGIN)
    assert "hunter2" not in got.text and "TOKEN" not in got.text
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0


def test_the_edition_metric_counts_a_partial_day_but_not_a_failed_mail(made):
    from briefing.edition import DELIVERED

    _, db, _ = made
    assert EDITION.last_success(db, DELIVERED) == 0
    bad = EDITION.start(db, "manual")
    EDITION.source(db, bad, "mail", 0, "failed: relay refused")
    EDITION.finish(db, bad)
    assert EDITION.last_success(db, DELIVERED) == 0
    ok = EDITION.start(db, "manual")
    EDITION.source(db, ok, "articles", 3, "1 summaries from feed text: the model gave none")
    EDITION.source(db, ok, "mail", 1)
    EDITION.finish(db, ok)
    assert EDITION.last_success(db, DELIVERED) > 0


def test_an_empty_day_row_is_not_an_edition_on_the_pages(made):
    c, db, _ = made
    db.run(
        "INSERT INTO days (day, built_at, counts, mail_state)"
        " VALUES ('2026-12-10', '2026-12-10 06:30:00', '{}', 'nothing to send: no new items')"
    )
    today = c.get("/").text
    assert "No edition yet" in today and "Last edition" not in today
    assert "2026-12-10" not in c.get("/days").text


def test_thumbs_down_takes_a_reason_from_the_list_only(made):
    c, db, s = made
    _, ids = built(db, s)
    assert 'value="bad:clickbait"' in c.get("/").text
    assert '<div class="row" role="group" aria-label="Vote on: ' in c.get("/").text

    def press(value):
        v = db.one("SELECT version FROM items WHERE id = ?", ids[0])["version"]
        return c.post(
            f"/items/{ids[0]}/vote",
            data={"rating": value, "version": v, "back": "/"},
            headers=ORIGIN,
            follow_redirects=False,
        )

    assert press("bad:clickbait").status_code == 303
    assert db.one("SELECT vote, reasons FROM items WHERE id = ?", ids[0])["reasons"] == "clickbait"
    assert "Bad: clickbait. Change the reasons" in c.get("/").text
    assert press("bad:made up").status_code == 400
    # a thumbs down with no reason can still be cleared from the page
    db.run("UPDATE items SET reasons = '' WHERE id = ?", ids[0])
    assert 'value="bad">Clear Bad</button>' in c.get("/").text
    assert press("bad").status_code == 303
    assert db.one("SELECT vote FROM items WHERE id = ?", ids[0])["vote"] is None
    assert "Clear Bad" not in c.get("/").text
    assert press("bad:clickbait").status_code == 303
    assert press("good:thin").status_code == 400
    assert db.one("SELECT reasons FROM items WHERE id = ?", ids[0])["reasons"] == "clickbait"


def test_the_mail_link_opens_that_days_edition(made):
    c, db, s = made
    _, ids = built(db, s)
    day = db.one("SELECT day FROM days")["day"]
    db.run("INSERT INTO days (day, built_at) VALUES ('2999-01-01', '2999-01-01T06:00:00Z')")
    db.run("UPDATE items SET day = '2999-01-01' WHERE id = ?", ids[-1])  # a newer edition
    assert 'href="/days/2999-01-01"' in c.get("/").text
    page = c.get(f"/?day={day}").text
    assert f'href="/days/{day}"' in page and 'href="/days/2999-01-01"' not in page
    assert f'name="back" value="/?day={day}"' in page  # a vote comes back to the same edition
    assert 'href="/days/2999-01-01"' in c.get("/?day=1999-01-01").text  # unknown: the newest

    # the button itself, a day late: the same edition in a browser and in the phone app
    _subject, html, text = letter.render(s, letter.content(db, day), db=db)
    button = unescape(re.findall(r'href="([^"]*/open\?[^"]*)"', html)[0])
    assert button in text
    button = button[button.index("/open?") :]

    def lands(agent):
        got = c.get(button, headers={"User-Agent": agent}, follow_redirects=False)
        assert got.status_code == 302
        return got.headers["location"]

    assert lands("Mozilla/5.0 (Macintosh)") == f"/?day={day}"
    # Every phone reaches the same web edition, even before the app has called.
    mobile = f"/?day={day}&fk_open=days%2F{day}"
    assert lands("Mozilla/5.0 (iPhone)") == mobile
    delivered = c.get(mobile, headers={"User-Agent": "iPhone"})
    assert delivered.status_code == 200
    assert f'href="briefing://open?path=days%2F{day}"' in delivered.text
    for version in ("0.7.0", "0.8.0"):
        c.get("/api/v1/today", headers={"User-Agent": f"Briefing/{version} (13; iOS 27.2)"})
        assert lands("Mozilla/5.0 (iPhone)") == mobile

    # every mailed story can be rated there, reasons included, on the page and on the phone
    mailed = {r["id"] for r in db.all("SELECT id FROM items WHERE day = ? AND pick = 1", day)}
    assert mailed and all(f'action="/items/{i}/vote"' in page for i in mailed)
    assert 'value="bad:thin"' in page
    phone = c.get(f"/api/v1/today?day={day}").json()
    assert phone["day"] == day and "thin" in phone["reasons"]
    assert {i["id"] for g in phone["groups"] for i in g["items"]} == mailed
    for other in ("", "?day=", "?day=1999-01-01", "?day=nonsense"):
        assert c.get(f"/api/v1/today{other}").json()["day"] == "2999-01-01", other


def test_the_phone_reads_today_and_votes(made):
    c, db, s = made
    built(db, s)
    today = c.get("/api/v1/today").json()
    assert today["day"] == db.one("SELECT day FROM days")["day"]
    assert today["reasons"] == [
        "not interested",
        "old news",
        "thin",
        "clickbait",
        "repeat",
        "other",
    ]
    assert today["groups"][0]["title"] == "Lead story"
    item = today["groups"][0]["items"][0]
    assert item["url"].startswith("https://") and item["vote"] == 0 and item["reasons"] == []

    def press(body):
        return c.put(f"/api/v1/items/{item['id']}/vote", json=body, headers=ORIGIN)

    # the phone sends no Origin header: the gateway has already checked its token
    r = c.put(
        f"/api/v1/items/{item['id']}/vote",
        json={"vote": "down", "reason": "thin", "seen": item["version"]},
    )
    assert r.status_code == 200
    assert r.json() == {
        "id": item["id"],
        "vote": -1,
        "reasons": ["thin"],
        "reasons_line": "thin",
        "version": item["version"] + 1,
    }
    stale = press({"vote": "up", "seen": item["version"]})
    assert stale.status_code == 409 and stale.json()["current"] == item["version"] + 1
    for bad in (
        {"vote": "down", "reason": "made up", "seen": item["version"] + 1},
        {"vote": "up", "reason": "thin", "seen": item["version"] + 1},
        {"vote": "sideways", "seen": item["version"] + 1},
        {"vote": "up"},
    ):
        assert press(bad).status_code == 422, bad
    assert (
        c.put(
            "/api/v1/items/999999/vote", json={"vote": "up", "seen": 1}, headers=ORIGIN
        ).status_code
        == 404
    )
    assert db.one("SELECT vote, reasons FROM items WHERE id = ?", item["id"])["reasons"] == "thin"


def test_the_phone_is_given_a_picks_picture(made):
    c, db, s = made
    built(db, s)
    lead = c.get("/api/v1/today").json()["groups"][0]["items"][0]
    assert 'class="story-photo"' not in c.get("/").text
    assert lead["lead"] is True and lead["picture"] is None  # no picture was stored
    assert c.get(f"/api/v1/items/{lead['id']}/picture").status_code == 404
    db.run("UPDATE items SET image = ? WHERE id = ?", b"\xff\xd8jpeg", lead["id"])
    lead = c.get("/api/v1/today").json()["groups"][0]["items"][0]
    assert lead["picture"] == f"/api/v1/items/{lead['id']}/picture"
    html = c.get("/").text
    assert 'class="item lead-story"' in html and 'class="story-title"' in html
    assert f'class="story-photo" src="{lead['picture']}"' in html
    assert 'class="story-photo"' not in c.get("/search?q=story").text
    got = c.get(lead["picture"])
    assert got.content == b"\xff\xd8jpeg" and got.headers["content-type"] == "image/jpeg"
    assert got.headers["cache-control"] == "private, max-age=86400, must-revalidate"
    again = c.get(lead["picture"], headers={"If-None-Match": got.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    assert c.get("/api/v1/items/999999/picture").status_code == 404


def test_the_phone_is_told_when_there_is_no_edition(made):
    c, _db, _s = made
    assert c.get("/api/v1/today").json()["day"] is None


def test_the_phone_is_told_both_the_kit_and_the_customer(made):
    c, db, s = made
    built(db, s)
    db.run("UPDATE items SET kit = 'Widgetd 4', customer = 'Example Cloud' WHERE pick = 1")
    lead = c.get("/api/v1/today").json()["groups"][0]["items"][0]
    assert lead["about"] == "Widgetd 4 · Example Cloud"


def test_a_story_about_one_thing_in_both_lists_names_it_once(made):
    c, db, s = made
    built(db, s)
    db.run("UPDATE items SET kit = 'Widgetd 4', customer = 'Widgetd 4' WHERE pick = 1")
    lead = c.get("/api/v1/today").json()["groups"][0]["items"][0]
    assert lead["about"] == "Widgetd 4" and lead["more"].count("Widgetd 4") == 1
    html = c.get("/").text
    assert "· Widgetd 4" in html and "· Widgetd 4 · Widgetd 4" not in html


def test_a_phone_registers_for_notifications_and_leaves(made):
    c, db, _s = made
    token = "ab" * 32
    count = "SELECT COUNT(*) AS n FROM fk_devices WHERE token = ?"
    r = c.put(f"/api/v1/devices/{token}", json={"environment": "production"})
    assert r.status_code == 204
    assert db.one(count, token)["n"] == 1
    assert c.delete(f"/api/v1/devices/{token}").status_code == 204
    assert db.one(count, token)["n"] == 0
    r = c.put("/api/v1/devices/not-a-token", json={"environment": "production"})
    assert r.status_code == 400
    assert list(r.json()) == ["error"]
    assert c.get("/api/v1/notifications").json() == {
        "items": [],
        "page": 1,
        "pages": 1,
        "per_page": 50,
        "total": 0,
    }


def test_rating_from_an_article_keeps_the_reader_on_that_article(made):
    client, db, settings = made
    _, ids = built(db, settings)
    path = f"/items/{ids[0]}"
    rating = client.get(f"/api/v1{path}/article").json()["rating"]
    page = client.get(path).text
    assert "Was this story useful?" in page and f'action="{path}/vote"' in page
    response = client.post(
        f"{path}/vote",
        data={"rating": "bad:thin", "version": rating["version"], "back": path},
        follow_redirects=False,
    )
    assert response.headers["location"].startswith(path)
    voted = client.get(f"/api/v1{path}/article").json()["rating"]
    assert voted["vote"] == -1 and voted["reasons"] == ["thin"]
    assert voted["version"] > rating["version"]


def test_the_phone_fixtures_are_the_routes_answers(made):
    """``tests/fixtures/phone/*.json`` are this app's exact answers to invented stories; the
    phone app decodes copies of them. After a deliberate change:
    ``FIXTURES=write python -m pytest tests/test_web.py``."""
    c, db, s = made
    _, ids = built(db, s)
    db.run("UPDATE items SET kit = 'Widgetd 4' WHERE id = ?", ids[0])
    db.run("INSERT INTO days (day, built_at) VALUES ('2999-01-01', '2999-01-01T06:00:00Z')")
    db.run("UPDATE items SET day = '2999-01-01'")  # a fixed day, whenever the test runs
    page = reader.page(data.ARTICLE, "https://news.example/story/0")
    said = {
        "points": ["The release closes a sign-in flaw.", "Versions 4.0 and 4.1 are affected."],
        "matters": "Anyone on the same network could sign in without a password.",
        "know": "Update to 4.2, then change the admin password.",
    }
    copies.keep(db, ids[0], page, False, said)
    db.run("UPDATE article_copies SET tried = fetched")  # nothing left to do
    copies.pictures(db, ids[0], lambda _url: data.picture())
    article = c.get(f"/api/v1/items/{ids[0]}/article")
    unread = c.get(f"/api/v1/items/{ids[1]}/article")  # its page gave nothing
    today = c.get("/api/v1/today")
    search = c.get("/api/v1/search?q=story")
    day = c.get("/api/v1/days/2999-01-01")
    sources_ = c.get("/api/v1/sources")
    profile = c.get("/api/v1/profile")
    lead = today.json()["groups"][0]["items"][0]
    db.run("UPDATE article_copies SET fetched = '2026-12-12 06:00:00'")  # it is in the version
    db.run("UPDATE days SET built_at = '2026-12-12T06:00:00Z'")
    bookmarks.put(db, ids[1], True, at="2026-12-12T07:00:00Z")
    recent = c.get("/api/v1/recent")
    voted = c.put(
        f"/api/v1/items/{lead['id']}/vote",
        json={"vote": "down", "reason": "thin", "seen": lead["version"]},
    )
    # Drop one item and then all of them to check both saved email screens.
    db.run(
        "INSERT OR IGNORE INTO days (day, built_at) VALUES ('2026-12-12', '2026-12-12T06:00:00Z')"
    )
    db.run("UPDATE items SET day = '2026-12-12'")
    on = replace(
        s,
        common=replace(
            s.common,
            mail_to="reader@example.test",
            mail_from="sender@example.test",
            smtp_host="mail.example.test",
        ),
    )
    assert letter.deliver(db, on, "2026-12-12", send=lambda *_: "sent") == "sent"
    db.run("DELETE FROM items WHERE id = ?", ids[-1])
    email = c.get("/api/v1/editions/1")
    db.run("DELETE FROM items")
    removed = c.get("/api/v1/editions/1")
    for name, got in (
        ("today", today),
        ("search", search),
        ("day", day),
        ("sources", sources_),
        ("profile", profile),
        ("article", article),
        ("unread", unread),
        ("recent", recent),
        ("voted", voted),
        ("email", email),
        ("removed", removed),
    ):
        assert got.status_code == 200, name
        text = json.dumps(got.json(), indent=2) + "\n"
        text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "2026-01-02T08:00:00Z", text)
        text = re.sub(r"pictures/[0-9a-f]{24}", "pictures/example", text)  # named by its bytes
        path = FIXTURES / f"{name}.json"
        if os.environ.get("FIXTURES") == "write":
            path.write_text(text, encoding="utf-8")
        # compared as values: the files are laid out by the formatter
        assert json.loads(text) == json.loads(path.read_text(encoding="utf-8")), name


def test_a_vote_sent_late_says_what_is_wanted_and_can_be_sent_twice(made):
    c, db, s = made
    _, ids = built(db, s)
    item = c.get("/api/v1/today").json()["groups"][0]["items"][0]

    def rate(vote, reasons=(), seen=item["version"], item_id=item["id"]):
        body = {"vote": vote, "reasons": list(reasons), "seen": seen}
        return c.put(f"/api/v1/items/{item_id}/rating", json=body, headers=ORIGIN)

    down = rate(-1, ["thin", "repeat"])
    assert down.status_code == 200
    assert (down.json()["vote"], down.json()["reasons"]) == (-1, ["thin", "repeat"])
    again = rate(-1, ["repeat", "thin"])  # its first answer was lost: the version is an old one
    assert again.status_code == 200 and again.json()["version"] == down.json()["version"]
    stale = rate(1)
    assert stale.status_code == 409 and "changed" in stale.json()["error"]
    cleared = rate(0, seen=down.json()["version"])
    assert cleared.json()["vote"] == 0 and cleared.json()["reasons"] == []
    assert rate(1, item_id=999999).status_code == 404
    for bad in (rate(2), rate(True), rate(1, ["thin"]), rate(-1, ["<b>"]), rate(-1, seen="1")):
        assert bad.status_code == 422
    assert len(ids) == 3


def test_what_to_keep_offline_follows_the_editions_the_copies_and_the_saved(made):
    c, db, s = made
    _, ids = built(db, s)

    def recent():
        got = c.get("/api/v1/recent").json()
        return got["editions"], *(
            {r["id"]: r["version"] for r in got[k]} for k in ("articles", "saved")
        )

    (edition_,), articles, saved = recent()
    assert set(articles) == set(ids) and not saved
    assert edition_["lead"] == db.one("SELECT title FROM items WHERE lead = 1")["title"]
    votes.vote(db, ids[0], "good", 1)
    first_vote = recent()[1]
    assert first_vote[ids[0]] != articles[ids[0]]
    assert first_vote[ids[1]] == articles[ids[1]]
    bookmarks.put(db, ids[1], True)
    db.run("UPDATE article_copies SET brief = '{}' WHERE item_id = ?", ids[0])
    db.run("DELETE FROM article_copies WHERE item_id = ?", ids[2])
    (voted,), now, saved = recent()
    assert voted["version"] != edition_["version"]
    db.run("UPDATE days SET mail_state = 'sent'")  # the line under the edition says so
    assert recent()[0][0]["version"] != voted["version"]
    assert set(now) == {ids[0]} and now[ids[0]] != first_vote[ids[0]]
    assert saved == {ids[1]: articles[ids[1]]}
    votes.vote(db, ids[1], "good", 1)
    voted_copy = recent()[2][ids[1]]
    assert voted_copy != saved[ids[1]]
    db.run("DELETE FROM article_copies")  # saved, and its copy is still to be made again
    assert recent()[1:] == ({}, {ids[1]: "pending 2"})
    votes.vote(db, ids[1], "good", 2)
    assert recent()[2][ids[1]] != "pending 2"
    db.run("UPDATE items SET day = '2020-01-01'")
    db.run("UPDATE days SET day = '2020-01-01'")
    assert recent()[0] == []


def test_a_sent_mail_is_in_the_notification_history(made):
    c, db, s = made
    built(db, s)
    day = db.one("SELECT day FROM days")["day"]
    mail = {"smtp_host": "smtp.example.test", "mail_from": "a@example.test"}
    on = replace(s, common=replace(s.common, mail_to="b@example.test", **mail))
    assert letter.deliver(db, on, day, send=lambda *a: "sent") == "sent"
    kept = c.get("/api/v1/notifications").json()["items"]
    assert len(kept) == 1 and kept[0]["title"].startswith("Briefing")
    assert kept[0]["title"] in c.get("/notifications").text


def test_a_failed_fetch_is_in_the_shared_metrics(made):
    c, db, _s = made
    run_id = FETCH.start(db, "manual")
    FETCH.finish(db, run_id, status="failed", error="ValueError")
    text = c.get("/metrics").text
    assert "fieldkit_run_last_status" in text
    assert "fieldkit_run_last_failure_timestamp_seconds" in text
    run_id = EDITION.start(db, "manual")
    EDITION.finish(db, run_id, status="failed", error="ValueError")
    assert re.search(
        r'fieldkit_run_last_failure_timestamp_seconds\{[^}]*ledger="edition"',
        c.get("/metrics").text,
    )


def test_each_runs_page_has_the_shared_button_for_its_own_job(made):
    c, _db, _s = made
    assert 'action="/runs/now"' in c.get("/runs").text
    assert 'action="/runs/editions/now"' in c.get("/runs/editions").text


def test_a_reddit_address_opens_in_the_chosen_client(made):
    c, db, s = made
    _, ids = built(db, s)
    there = "https://www.reddit.com/r/example/comments/abc/a_post/"
    db.run("UPDATE items SET url = ? WHERE id = ?", there, ids[0])
    day = db.one("SELECT day FROM days")["day"]

    def mailed():
        return letter.render(s, letter.content(db, day), db=db)

    story = f"/items/{ids[0]}"  # the page with the button that opens the original
    assert f'href="{story}"' in c.get("/").text
    assert f'href="{there}"' in c.get(story).text and there in mailed()[1]  # Default: as stored
    assert 'href="/open/reddit"' in c.get("/profile").text
    kept = c.post(
        "/open/reddit", data={"client": "narwhal"}, headers=ORIGIN, follow_redirects=False
    )
    assert kept.status_code == 303
    by_app = (
        "/open/reddit?u=https%3A%2F%2Fwww.reddit.com%2Fr%2Fexample%2Fcomments%2Fabc%2Fa_post%2F"
    )
    page = c.get(story).text
    assert by_app in page and f'href="{there}"' not in page
    assert page.count("/open/reddit?u=") == 1  # no other story's address changes
    _subject, html, text = mailed()
    assert by_app in html and by_app in text and there not in html
    assert "narwhal://" not in html  # a mail client drops a link that is not http(s)


def test_a_thumb_pressed_in_a_mail_already_sent_still_sets_the_vote(made):
    c, db, s = made
    _, ids = built(db, s)
    page = letter.content(db, db.one("SELECT day FROM days")["day"])
    _subject, html, _text = letter.render(s, page, db=db)
    assert letter.VOTE not in html and ">Good<" not in html and ">Bad<" not in html
    choices = verdict.mail(db, s.common, letter.VOTE, item=ids[0])  # as sent until 2026-12-15
    up = choices[0][1]
    link = up[up.index("/mail/vote") :]
    press = {"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate"}
    press |= {"sec-fetch-dest": "document", "sec-fetch-user": "?1"}

    def vote():
        return db.one("SELECT vote, version FROM items WHERE id = ?", ids[0])

    # a prefetch, or a client that says nothing, is shown the button and records nothing
    for said in ({}, {**press, "sec-purpose": "prefetch"}):
        assert c.get(link, headers=said).status_code == 200 and vote()["vote"] is None
    assert (
        c.get(link.replace("rating=good", "rating=bad"), headers=press).status_code == 400
    )  # not ours
    assert vote()["vote"] is None
    done = c.get(link, headers=press)
    assert done.status_code == 200 and "is rated Good." in done.text and vote()["vote"] == "good"
    version = vote()["version"]
    assert c.get(link, headers=press).status_code == 200  # pressed again: it sets, never toggles
    assert (vote()["vote"], vote()["version"]) == ("good", version)
    fields = dict(x.split("=") for x in link.split("?")[1].split("&"))
    elsewhere = {"Origin": "https://elsewhere.example", "sec-fetch-site": "cross-site"}
    assert c.post("/mail/vote", data=fields, headers=elsewhere).status_code == 403
    # Undo carries what the press replaced and the version it left
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', done.text))
    assert form["was"] == "" and form["version"] == str(version)
    forged = c.post("/mail/vote", data={**form, "was": "-1"}, headers=ORIGIN)
    assert forged.status_code == 400 and vote()["vote"] == "good"  # the state is signed
    # voted on since (down, with a reason, then up again): Undo leaves it alone
    votes.vote(db, ids[0], "bad", version, "thin")
    votes.vote(db, ids[0], "good", version + 1)
    kept = c.post("/mail/vote", data=form, headers=ORIGIN)
    assert "voted on since" in kept.text and vote()["vote"] == "good"
    # a press that replaces a thumbs down with a reason: Undo puts both back
    votes.vote(db, ids[0], "bad", vote()["version"])
    votes.vote(db, ids[0], "bad", vote()["version"], "thin")
    at = db.one("SELECT voted_at FROM items WHERE id = ?", ids[0])["voted_at"]
    again = c.get(link, headers=press)
    form = dict(re.findall(r'name="(\w+)" value="([^"]*)"', again.text))
    assert vote()["vote"] == "good" and form["was"] == "bad" and form["reasons"] == "thin"
    undone = c.post("/mail/vote", data=form, headers=ORIGIN)
    row = db.one("SELECT vote, reasons, voted_at FROM items WHERE id = ?", ids[0])
    assert "as it was" in undone.text
    assert (row["vote"], row["reasons"], row["voted_at"]) == ("bad", "thin", at)
    # a press that changes nothing: its Undo changes nothing either, not even the version
    same = c.get(link.replace("rating=good", "rating=bad"), headers=press)
    assert same.status_code == 400  # (not signed for down: use the mail's own down link)
    down = choices[1][1]
    same = c.get(down[down.index("/mail/vote") :], headers=press)
    form, before = dict(re.findall(r'name="(\w+)" value="([^"]*)"', same.text)), vote()["version"]
    c.post("/mail/vote", data=form, headers=ORIGIN)
    assert (vote()["vote"], vote()["version"]) == ("bad", before)
