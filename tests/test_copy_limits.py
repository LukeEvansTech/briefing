"""How many copies opening stories starts: a number a day, and only so many made or waiting at once.
No page is read here: a stand-in stores each copy."""

import sqlite3
import threading

import pytest
from briefing import copies
from briefing.feeds import Page
from fieldkit import bookmarks, runs

from . import data

FEED = "What the feed said."
WORDS = "An invented sentence about an invented network with nothing in it to act on. " * 8
SAID = {"points": ["It is invented."], "matters": "It does not.", "know": ""}
LATER = "The full article is not copied yet. Open the story again later."


class Filler:
    """Stands in for ``copies.fill``: stores a whole copy, once ``gate`` is open."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.gate.set()
        self.made: list[int] = []

    def __call__(self, db, item, _get, _model) -> None:
        assert self.gate.wait(30)
        self.made.append(item["id"])
        blocks = [{"type": "paragraph", "text": WORDS}]
        copies.keep(db, item["id"], Page.of(WORDS, blocks=blocks), False, SAID)


@pytest.fixture
def filler(monkeypatch):
    stand_in = Filler()
    monkeypatch.setattr(copies, "fill", stand_in)
    yield stand_in
    stand_in.gate.set()  # a test that failed leaves no thread waiting


def stories(db, n):
    return data.items(db, data.source(db), data.entries(n, text=FEED))


def story(db, item_id):
    return dict(db.one(copies.ITEM, item_id))


def article(client, item_id):
    return client.get(f"/api/v1/items/{item_id}/article").json()


def test_a_burst_of_opens_starts_no_more_than_the_days_number(made, filler, monkeypatch):
    client, db, _ = made
    monkeypatch.setattr(copies, "OPENED_MAX", 3)
    ids = stories(db, 7)
    assert client.get(f"/items/{ids[0]}").status_code == 200  # the page and the phone count as one
    assert all(article(client, i)["waiting"] for i in ids[1:3])
    for item_id in ids[3:]:
        got = article(client, item_id)
        assert got["waiting"] is None and got["notice"].startswith(LATER)
        assert got["blocks"] == [{"type": "paragraph", "text": FEED}]
        html = client.get(f"/items/{item_id}").text
        assert LATER in html and FEED in html and "http-equiv" not in html
    client.app.state.copier.wait()
    assert sorted(filler.made) == ids[:3]


def test_pending_article_keeps_the_text_and_refreshes_only_its_status(made, filler):
    client, db, _ = made
    (item,) = stories(db, 1)
    filler.gate.clear()
    try:
        page = client.get(f"/items/{item}").text
        assert FEED in page and "http-equiv" not in page
        assert f'data-article="/api/v1/items/{item}/article"' in page
        check = f"/items/{item}?updated=1"
        assert f'href="{check}">Check again' in page
        retry = client.get(check).text
        assert f'href="/items/{item}?updated=2">Check again' in retry
        assert client.get("/article.js").status_code == 200
    finally:
        filler.gate.set()
        client.app.state.copier.wait()
    ready = client.get(f"{check}#summary").text
    assert 'id="summary"' in ready and "Why it matters" in ready
    assert "data-article=" not in ready


def test_a_stored_copy_is_shown_when_the_days_number_is_used_up(made, filler, monkeypatch):
    client, db, _ = made
    monkeypatch.setattr(copies, "OPENED_MAX", 1)
    first, second = stories(db, 2)
    assert article(client, first)["waiting"]
    client.app.state.copier.wait()
    assert article(client, second)["notice"].startswith(LATER)
    got = article(client, first)
    assert got["waiting"] is got["notice"] is None and got["summary"] == SAID
    assert got["blocks"] == [{"type": "paragraph", "text": WORDS}]
    assert WORDS.strip() in client.get(f"/items/{first}").text
    assert filler.made == [first]


def test_a_failed_counter_write_still_shows_the_story(settings, db, filler, monkeypatch):
    copier = copies.Copier(db, settings())
    partial, fresh = stories(db, 2)
    blocks = [{"type": "paragraph", "text": WORDS}]
    copies.keep(db, partial, Page.of(WORDS, blocks=blocks), False, None)

    def refused(key, _value):
        assert key == copies.OPENED
        raise sqlite3.OperationalError()

    monkeypatch.setattr(db, "put", refused)
    for item_id, text in [(partial, WORDS), (fresh, FEED)]:
        shown = copies.view(db, copier, item_id)
        assert shown["waiting"] is None
        assert shown["blocks"] == [{"type": "paragraph", "text": text}]
    copier.wait()
    assert not filler.made


def test_saved_stories_are_copied_when_the_days_number_is_used_up(made, filler, monkeypatch):
    client, db, _ = made
    copier = client.app.state.copier
    monkeypatch.setattr(copies, "OPENED_MAX", 1)
    opened, by_the_pass, by_opening, neither = stories(db, 4)
    assert article(client, opened)["waiting"]
    copier.wait()
    bookmarks.put(db, by_the_pass, True)
    copier.open_saved()
    copier.wait()
    bookmarks.put(db, by_opening, True)
    assert article(client, by_opening)["waiting"]
    copier.wait()
    assert article(client, neither)["waiting"] is None
    assert filler.made == [opened, by_the_pass, by_opening]


def test_saved_stories_use_up_none_of_the_days_number(made, filler, monkeypatch):
    client, db, _ = made
    copier = client.app.state.copier
    monkeypatch.setattr(copies, "OPENED_MAX", 1)
    first, second, other = stories(db, 3)
    for item_id in (first, second):
        bookmarks.put(db, item_id, True)
    copier.open_saved()
    assert article(client, other)["waiting"]
    copier.wait()
    assert sorted(filler.made) == [first, second, other]


def test_the_number_starts_again_on_the_owners_next_day(settings, db, filler, monkeypatch):
    s = settings(BRIEFING_TZ="Asia/Tokyo")
    monkeypatch.setattr(copies, "OPENED_MAX", 1)
    first, second = (story(db, i) for i in stories(db, 2))
    clock = {"now": "2026-01-02 14:59:59"}  # a second before midnight in Tokyo
    monkeypatch.setattr(runs, "now", lambda: clock["now"])
    copier = copies.Copier(db, s)
    assert copier.open(first)
    copier.wait()
    assert not copier.open(second)
    copier = copies.Copier(db, s)  # a restart goes on counting
    assert not copier.open(second)
    clock["now"] = "2026-01-02 15:00:00"
    assert copier.open(second)
    copier.wait()
    assert filler.made == [first["id"], second["id"]]


@pytest.mark.parametrize("saved", [False, True])
def test_a_failed_start_leaves_room_for_another_try(settings, db, filler, monkeypatch, saved):
    copier = copies.Copier(db, settings())
    first, item_id = stories(db, 2)
    assert copier.open(story(db, first))
    copier.wait()
    if saved:
        bookmarks.put(db, item_id, True)
    before = db.get(copies.OPENED, None)

    def refused(_thread):
        raise RuntimeError()

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refused)
        shown = copies.view(db, copier, item_id)
        assert shown["waiting"] is None and shown["blocks"][0]["text"] == FEED
    assert db.get(copies.OPENED, None) == before
    assert copier.open(story(db, item_id))
    copier.wait()
    assert filler.made == [first, item_id]


def test_many_stories_due_at_once_start_no_more_threads_than_may_wait(settings, db, filler):
    copier = copies.Copier(db, settings())
    kept, *due = (story(db, i) for i in stories(db, copies.MAKING_MAX + 6))
    assert copier.open(kept)
    copier.wait()
    filler.gate.clear()
    before = set(threading.enumerate())
    asked = [copier.open(item) for item in due]
    assert asked == [True] * copies.MAKING_MAX + [False] * 5
    assert len(set(threading.enumerate()) - before) == copies.MAKING_MAX
    assert copier.open(due[0])  # still being made: nothing more is started
    shown = copies.view(db, copier, kept["id"])
    assert shown is not None and shown["summary"] == SAID and shown["notice"] is None
    late = copies.view(db, copier, due[-1]["id"])
    assert late is not None and late["waiting"] is None and late["notice"].startswith(LATER)
    # what was refused was not counted
    assert db.get(copies.OPENED, None)["started"] == copies.MAKING_MAX + 1
    filler.gate.set()
    copier.wait()
    assert copier.open(due[-1])
    copier.wait()
    assert len(filler.made) == copies.MAKING_MAX + 2


def test_saved_stories_past_the_waiting_limit_come_with_the_next_pass(settings, db, filler):
    copier = copies.Copier(db, settings())
    ids = stories(db, copies.MAKING_MAX + 2)
    for item_id in ids:
        bookmarks.put(db, item_id, True)
    filler.gate.clear()
    before = set(threading.enumerate())
    copier.open_saved()
    assert len(set(threading.enumerate()) - before) == copies.MAKING_MAX
    filler.gate.set()
    copier.wait()
    assert len(filler.made) == copies.MAKING_MAX
    copier.open_saved()
    copier.wait()
    assert sorted(filler.made) == ids
