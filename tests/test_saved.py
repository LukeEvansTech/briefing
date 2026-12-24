"""Saved articles: what is kept, what goes after 14 days, and the copy sent to the archive.
Every story here is invented, and the archive is a stand-in."""

import datetime as dt
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from briefing import copies, sources
from briefing.feeds import Page
from fastapi.testclient import TestClient
from fieldkit import archive, bookmarks, net, runs

from . import data
from .conftest import HOST

NOW = dt.datetime(2026, 1, 20, 4, 30, tzinfo=dt.timezone.utc)
WORDS = "An invented sentence about an invented network with nothing in it to act on. " * 8


def article(db, item_id, text=WORDS, age=None):
    """A finished copy with one picture, made ``age`` before ``NOW``."""
    copies.keep(
        db, item_id, Page.of(text, blocks=[{"type": "paragraph", "text": text}]), False, None
    )
    db.run(
        "INSERT INTO article_pictures (item_id, name, jpeg) VALUES (?, ?, ?)",
        item_id,
        "a" * 24,
        data.picture(),
    )
    if age is not None:
        at = (NOW - age).strftime(runs.FORMAT)
        db.run("UPDATE article_copies SET fetched = ? WHERE item_id = ?", at, item_id)


def held(db):
    return [r["item_id"] for r in db.all("SELECT item_id FROM article_copies ORDER BY item_id")]


def stories(db, n, copied=False):
    ids = data.items(db, data.source(db), data.entries(n))
    for item_id in ids if copied else []:
        article(db, item_id)
    return ids


# --- how long a copy is kept -----------------------------------------------------------------


def test_a_copy_goes_after_fourteen_days_and_its_story_stays(db):
    edge, over = stories(db, 2)
    article(db, edge, age=dt.timedelta(days=14))
    article(db, over, age=dt.timedelta(days=14, seconds=1))
    db.run("UPDATE items SET summary = 'What happened.', vote = 'good' WHERE id = ?", over)
    assert copies.expire(db, dry=True, now=NOW) == (1, 0) and held(db) == [edge, over]
    assert copies.expire(db, now=NOW) == (1, 0)
    assert held(db) == [edge]
    assert [r["item_id"] for r in db.all("SELECT item_id FROM article_pictures")] == [edge]
    row = db.one("SELECT summary, vote FROM items WHERE id = ?", over)
    assert tuple(row) == ("What happened.", "good")


def test_a_saved_article_outlives_retention_until_it_is_unsaved(made):
    client, db, _ = made
    old, other = stories(db, 2)
    for item_id in (old, other):
        article(db, item_id, age=dt.timedelta(days=60))
    assert client.put(f"/api/v1/saved/{old}", json={"saved": True}).json()["saved"] is True
    assert copies.expire(db, now=NOW) == (1, 1) and held(db) == [old]
    assert db.one("SELECT COUNT(*) AS n FROM article_pictures")["n"] == 1
    client.put(f"/api/v1/saved/{old}", json={"saved": False})
    assert held(db) == [old]  # not at once
    assert copies.expire(db, now=NOW) == (1, 0) and held(db) == []


def test_a_saved_article_stays_as_it_was_saved(db):
    (item_id,) = stories(db, 1)
    article(db, item_id)
    bookmarks.put(db, item_id, True)
    changed = Page.of("Changed. " * 80, blocks=[{"type": "paragraph", "text": "Changed."}])
    copies.keep(db, item_id, changed, False, None)
    assert copies.view(db, None, item_id)["blocks"] == [{"type": "paragraph", "text": WORDS}]
    bookmarks.put(db, item_id, False)
    copies.keep(db, item_id, changed, False, None)
    assert copies.view(db, None, item_id)["blocks"] == [{"type": "paragraph", "text": "Changed."}]


def test_a_saved_story_that_was_not_read_can_still_be(db):
    (item_id,) = stories(db, 1)
    copies.keep(db, item_id, Page.of("", missing="the site could not be reached"), True, None)
    bookmarks.put(db, item_id, True)
    article(db, item_id)
    assert copies.view(db, None, item_id)["blocks"][0]["text"] == WORDS


def test_a_story_saved_after_its_copy_had_gone_is_copied_again(made, monkeypatch):
    client, db, _ = made
    gone, _unsaved, has = stories(db, 3)
    article(db, has)
    for item_id in (gone, has):
        client.put(f"/api/v1/saved/{item_id}", json={"saved": True, "at": "2026-01-02T07:00:00Z"})
    asked = []
    monkeypatch.setattr(copies.Copier, "open", lambda _self, item: asked.append(item["id"]))
    client.app.state.copier.open_saved()
    assert asked == [gone]


def test_a_source_with_a_saved_article_is_not_removed(made):
    client, db, _ = made
    (item_id,) = stories(db, 1)
    source = db.one("SELECT id, version FROM sources")
    bookmarks.put(db, item_id, True)
    page = client.post(f"/sources/{source['id']}/delete", data={"version": source["version"]})
    assert "has saved articles" in page.text and db.one("SELECT 1 FROM items")
    bookmarks.put(db, item_id, False)
    assert sources.delete(db, source["id"], source["version"]) == "deleted"


# --- the pages -------------------------------------------------------------------------------


def test_save_on_the_article_page_lists_it(made):
    client, db, _ = made
    (item_id,) = stories(db, 1)
    article(db, item_id)
    title = db.one("SELECT title FROM items")["title"]
    assert "Nothing saved yet" in client.get("/saved").text
    assert client.get(f"/api/v1/items/{item_id}/article").json()["saved"] is False
    back = f"/items/{item_id}"
    page = client.post("/saved", data={"key": item_id, "saved": 1, "back": back})
    assert page.url.path == back and 'aria-pressed="true"' in page.text
    listed = client.get("/saved").text
    assert title in listed and f'href="{back}"' in listed and "Saved articles" in listed
    (row,) = client.get("/api/v1/saved").json()["items"]
    assert (row["key"], row["name"]) == (str(item_id), title)
    assert row["photo"] == copies.picture_path(item_id, "a" * 24)
    assert client.get(f"/api/v1/items/{item_id}/article").json()["saved"] is True


def test_a_save_from_another_site_is_refused(made):
    client, db, _ = made
    (item_id,) = stories(db, 1)
    away = {"Sec-Fetch-Site": "cross-site", "Origin": "https://elsewhere.example"}
    said = client.post("/saved", data={"key": item_id, "saved": 1}, headers=away)
    assert said.status_code == 403 and not bookmarks.saved(db, [item_id])


# --- the archive -----------------------------------------------------------------------------


class Archive:
    """What the service holds, and what it says next instead of doing its work."""

    def __init__(self):
        self.held, self.calls, self.say, self.lose = [], [], None, False

    def __call__(self, method, url, *, json_body, bearer, **_kw):
        assert method == "POST" and url.startswith("https://api.raindrop.io/") and bearer
        path = url.rpartition("/v1/")[2]
        self.calls.append(path)
        if isinstance(self.say, int):
            return net.Response(self.say, {}, b"their words", 0, 1, 0)
        if self.say:
            raise self.say
        if path == "import/url/exists":
            at = [i for i, one in enumerate(self.held) if one["link"] == json_body["urls"][0]]
            return self.answer({"result": bool(at), "ids": at})
        self.held.append(json_body)
        if self.lose:
            raise net.GaveUp("POST api.raindrop.io: timed out")
        return self.answer({"result": True, "item": {"_id": len(self.held) - 1}})

    @staticmethod
    def answer(body):
        return net.Response(200, {}, json.dumps(body).encode(), 0, 1, 0)


@pytest.fixture
def there(monkeypatch):
    service = Archive()
    monkeypatch.setattr(net, "request", service)
    monkeypatch.setattr(archive, "PAUSE", 0)
    return service


@pytest.fixture
def on(settings):
    """The app with an archive, its database and the token."""
    from briefing.db import open_db
    from briefing.web import create_app

    token = "invented-" + "token"
    s = settings(BRIEFING_PUBLIC_URL=f"https://{HOST}", BRIEFING_ARCHIVE_TOKEN=token)
    assert token not in repr(s)
    base = open_db(s.common.db_path)
    return TestClient(create_app(s, base), base_url=f"https://{HOST}"), base, token


def save(client, item_id, saved=True):
    said = client.put(f"/api/v1/saved/{item_id}", json={"saved": saved})
    assert said.status_code == 200 and said.json()["saved"] is saved


def sends(db):
    return [dict(r) for r in db.all("SELECT * FROM fk_archive ORDER BY key")]


def run(db, token):
    """The pass the app schedules."""
    archive.run(db, token, "briefing", lambda key: copies.page(db, key))


def gauge(client):
    name = "briefing_archive_oldest_unsent_timestamp_seconds "
    return float(client.get("/metrics").text.split("\n" + name)[1].split()[0])


def test_a_saved_article_is_sent_once_with_its_address_and_title_only(on, there):
    client, db, token = on
    (item_id,) = stories(db, 1, copied=True)
    save(client, item_id)
    assert not there.calls  # the save itself asks nothing
    run(db, token)
    item = db.one("SELECT url, title FROM items")
    (sent,) = there.held
    assert sent == {
        "link": item["url"],
        "title": item["title"],
        "tags": ["briefing"],
        "pleaseParse": {},
    }
    assert sends(db)[0]["archive_id"] == "0" and sends(db)[0]["sent"]
    run(db, token)
    save(client, item_id, False)  # the archive keeps its copy
    save(client, item_id)
    run(db, token)
    assert there.calls == ["import/url/exists", "raindrop"]


@pytest.mark.parametrize(
    "down", [503, 429, 401, 404, net.GaveUp("POST api.raindrop.io: timed out")]
)
def test_a_save_waits_while_the_archive_is_down(on, there, caplog, down):
    client, db, token = on
    first, second = stories(db, 2, copied=True)
    there.say = down
    save(client, first)
    save(client, second)
    run(db, token)
    assert len(there.calls) == 2  # each is tried once a pass
    assert gauge(client) == archive.oldest(db) > 0
    assert (str(down) if isinstance(down, int) else "GaveUp") in caplog.text
    assert "their words" not in caplog.text and token not in caplog.text
    there.say = None
    run(db, token)
    assert len(there.held) == 2 and gauge(client) == 0


def test_an_answer_that_was_lost_makes_no_second_copy(on, there):
    client, db, token = on
    (item_id,) = stories(db, 1, copied=True)
    save(client, item_id)
    there.lose = True
    run(db, token)
    assert len(there.held) == 1 and not sends(db)[0]["sent"]
    run(db, token)
    assert len(there.held) == 1 and sends(db)[0]["archive_id"] == "0"


def test_an_address_the_archive_refuses_is_left_out_and_holds_up_nothing(on, there):
    client, db, token = on
    first, second = stories(db, 2, copied=True)
    save(client, first)
    there.say = 400
    run(db, token)
    assert sends(db)[0]["refused"] and archive.oldest(db) == 0
    there.say = None
    save(client, second)
    run(db, token)
    assert len(there.held) == 1


def test_an_article_unsaved_before_it_is_sent_is_not_sent(on, there):
    client, db, token = on
    (item_id,) = stories(db, 1, copied=True)
    save(client, item_id)
    save(client, item_id, False)
    run(db, token)
    assert not there.calls and not sends(db)


def test_with_no_token_nothing_is_queued_or_sent(made, there):
    client, db, s = made
    (item_id,) = stories(db, 1, copied=True)
    save(client, item_id)
    run(db, s.archive_token)
    assert not sends(db) and not there.calls and gauge(client) == 0


def test_what_was_saved_with_no_token_is_sent_once_there_is_one(made, there, monkeypatch):
    from briefing import web

    client, db, s = made
    first, second, dropped = stories(db, 3, copied=True)
    for item_id in (first, second, dropped):
        save(client, item_id)
    save(client, dropped, False)
    jobs = {}
    monkeypatch.setattr(
        web.scheduler, "start", lambda _when, _tz, job, name: jobs.update({name: job})
    )
    monkeypatch.setattr(web.threading, "Thread", lambda **_kw: SimpleNamespace(start=lambda: None))
    web.start_jobs(db, s, client.app.state.copier)
    jobs["saved articles"]()
    assert not sends(db) and not there.calls
    web.start_jobs(db, replace(s, archive_token="invented-" + "token"), client.app.state.copier)
    jobs["saved articles"]()
    assert [r["key"] for r in sends(db) if r["sent"]] == [str(first), str(second)]
    calls = len(there.calls)
    jobs["saved articles"]()  # each is sent once
    assert len(there.held) == 2 and len(there.calls) == calls


def test_a_reddit_story_waits_for_its_copy_and_is_sent_by_the_article_it_links_to(on, there):
    client, db, token = on
    (item_id,) = stories(db, 1)
    save(client, item_id)
    run(db, token)
    assert not there.calls and gauge(client) > 0
    article(db, item_id)
    db.run("UPDATE article_copies SET url = 'https://news.example/linked'")
    run(db, token)
    assert there.held[0]["link"] == "https://news.example/linked"


def test_an_article_unsaved_while_others_are_sent_is_not_sent(on, there, monkeypatch):
    client, db, token = on
    first, second = stories(db, 2, copied=True)
    save(client, first)
    save(client, second)

    def meanwhile(*args, **kw):
        if db.one("SELECT 1 FROM fk_archive WHERE key = ?", str(second)):
            save(client, second, False)
        return there(*args, **kw)

    monkeypatch.setattr(net, "request", meanwhile)
    run(db, token)
    assert len(there.held) == 1 and [r["key"] for r in sends(db)] == [str(first)]


def test_a_database_from_before_this_gains_the_tables_and_keeps_its_copies(db):
    from briefing.db import open_db

    (item_id,) = stories(db, 1, copied=True)
    with db.tx() as c:
        for table in ("fk_bookmarks", "fk_retention", "fk_archive"):
            c.execute(f"DROP TABLE {table}")
    again = open_db(db.path)
    assert held(again) == [item_id] and not bookmarks.saved(again, [item_id])
    assert not sends(again)


def test_the_queue_of_0_28_moves_to_the_shared_table(db, there):
    from briefing.db import open_db

    first, second = stories(db, 2, copied=True)
    with db.tx() as c:
        c.execute(
            "CREATE TABLE archive_sends (item_id INTEGER PRIMARY KEY REFERENCES items(id)"
            " ON DELETE CASCADE, queued TEXT NOT NULL, sent TEXT, archive_id TEXT,"
            " refused INTEGER NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0)"
        )
        at = "2026-01-02 07:00:00"
        c.execute("INSERT INTO archive_sends VALUES (?, ?, ?, '77', 0, 0)", (first, at, at))
        c.execute("INSERT INTO archive_sends VALUES (?, ?, NULL, NULL, 0, 3)", (second, at))
    again = open_db(db.path)
    assert [(r["key"], r["archive_id"], r["tries"]) for r in sends(again)] == [
        (str(first), "77", 0),
        (str(second), None, 3),
    ]
    assert not again.all("SELECT 1 FROM sqlite_master WHERE name = 'archive_sends'")
    run(open_db(db.path), "invented-" + "token")
    assert len(there.held) == 1
