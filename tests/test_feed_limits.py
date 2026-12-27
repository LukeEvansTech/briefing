"""The limits on an entry's address and title, on an ``xml:base`` and on the entries of a feed."""

import datetime as dt
import json
from xml.sax.saxutils import escape, quoteattr

import pytest
from briefing import feeds, fetch, reader
from fieldkit import runs

from . import data

KINDS = ["atom", "rss", "rdf", "json"]
SITE = "https://long.example/"
FEED = SITE + "feed"
ATOM_NS = 'xmlns="http://www.w3.org/2005/Atom"'
RDF_NS = 'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"'


def feed(kind, entries):
    """A feed of (address, title, date) entries; an empty title or date is left out."""
    if kind == "json":
        items = [
            {"id": url, "url": url, "title": title, "date_published": when}
            for url, title, when in entries
        ]
        return json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": items}).encode()
    made = []
    for url, title, when in entries:
        name = f"<title>{escape(title)}</title>" if title else ""
        if kind == "atom":
            date = f"<updated>{when}</updated>" if when else ""
            made.append(f"<entry>{name}<link href={quoteattr(url)}/>{date}</entry>")
        else:
            date = f"<date>{when}</date>" if when else ""
            made.append(f"<item>{name}<link>{escape(url)}</link>{date}</item>")
    inside = "".join(made)
    if kind == "atom":
        return f"<feed {ATOM_NS}>{inside}</feed>".encode()
    if kind == "rdf":
        return f"<rdf:RDF {RDF_NS}><channel/>{inside}</rdf:RDF>".encode()
    return f'<rss version="2.0"><channel>{inside}</channel></rss>'.encode()


def address(length):
    return SITE + "a" * (length - len(SITE))


def day(n):
    return f"2026-12-{n:02d}T08:00:00Z"


@pytest.mark.parametrize("kind", KINDS)
def test_an_entry_with_an_address_over_the_limit_is_left_out(kind):
    longest = address(feeds.URL_MAX)
    body = feed(kind, [(longest + "a", "Over", ""), (longest, "At", ""), (SITE, "Short", "")])
    got = feeds.parse(body, FEED)
    assert [(e.title, e.url) for e in got] == [("At", longest), ("Short", SITE)]


@pytest.mark.parametrize("kind", KINDS)
def test_the_limit_is_on_the_resolved_address(kind):
    body = feed(kind, [("a" * (feeds.URL_MAX - 5), "Over", ""), ("b", "Short", "")])
    assert [e.url for e in feeds.parse(body, FEED)] == [SITE + "b"]


@pytest.mark.parametrize("kind", KINDS)
def test_an_address_used_as_the_title_is_cut_like_a_title(kind):
    url = address(feeds.URL_MAX)
    got = feeds.parse(feed(kind, [(url, "", ""), (url + "a", "", "")]), FEED)
    assert [(e.title, e.url) for e in got] == [(url[: feeds.TITLE_MAX], url)]


@pytest.mark.parametrize("kind", KINDS)
def test_an_address_with_a_control_character_is_left_out(kind):
    body = feed(kind, [(SITE + "a\x7fb", "Odd", ""), (SITE + "c", "Fine", "")])
    assert [e.title for e in feeds.parse(body, FEED)] == ["Fine"]


@pytest.mark.parametrize("char", ["\n", "\r", "\t", "\0", "\x1b", "\x7f", "\x85", " "])
def test_a_link_holds_no_line_break_or_control_character(char):
    assert feeds.web_link(f"{SITE}a{char}b") == ""
    # resolving may take a line break out of an address; what is left is then a plain one
    assert feeds.web_link(f"a{char}b", FEED) in ("", SITE + "ab")
    assert feeds.web_link(f" {SITE}a\n") == SITE + "a"  # space around an address is no part of it


def test_a_long_final_query_keeps_the_redirected_base():
    moved = SITE.replace("long.", "moved.") + "news/"
    final = moved + "index?q=" + "q" * feeds.URL_MAX
    assert not feeds.web_link(final)
    body = feed("atom", [("one", "Story", ""), ("#part", "Too long", "")])
    got = feeds.fetch(FEED, opener=lambda *_: data.Resp(body, url=final))
    assert [e.url for e in feeds.parse(body, got.url)] == [moved + "one"]
    html = b'<article><p>News</p><img src="photo.jpg"></article>'
    page = reader.read_page(FEED, opener=lambda *_a, **_kw: data.page(html, url=final))
    assert [b["url"] for b in page.blocks if b["type"] == "image"] == [moved + "photo.jpg"]


def test_a_permalink_guid_has_the_same_limits():
    items = [address(feeds.URL_MAX + 1), SITE + "a&#10;b", SITE + "4"]
    inside = "".join(f"<item><title>T</title><guid>{g}</guid></item>" for g in items)
    body = f'<rss version="2.0"><channel>{inside}</channel></rss>'.encode()
    assert [e.url for e in feeds.parse(body, FEED)] == [SITE + "4"]


def test_an_xml_base_over_the_limit_is_ignored():
    base = f'xml:base="{address(100_000)}/"'
    entry = '<entry><title>T</title><link href="{}"/></entry>'
    many = "".join(entry.format(n) for n in range(500))
    got = feeds.parse(f"<feed {ATOM_NS} {base}>{many}</feed>".encode(), FEED)
    assert [e.url for e in got] == [f"{SITE}{n}" for n in range(500)]
    body = f"""<feed {ATOM_NS} xml:base="{SITE}news/">
<entry {base}><title>On the entry</title><link href="1"/></entry>
<entry><title>On the link</title><link {base} href="2"/></entry></feed>"""
    assert [e.url for e in feeds.parse(body.encode(), FEED)] == [SITE + "news/1", SITE + "news/2"]


def test_an_xml_base_that_makes_the_base_too_long_is_ignored():
    part = "a" * (feeds.URL_MAX - 100) + "/"
    body = f"""<feed {ATOM_NS} xml:base="{part}"><entry xml:base="{part}"><title>T</title>
<link href="1"/></entry></feed>"""
    assert [e.url for e in feeds.parse(body.encode(), FEED)] == [f"{SITE}{part}1"]


@pytest.mark.parametrize("kind", KINDS)
def test_a_feed_up_to_the_limit_is_read_whole_in_its_own_order(kind, monkeypatch):
    monkeypatch.setattr(feeds, "ENTRIES_MAX", 4)
    body = feed(kind, [(f"{SITE}{n}", f"T{n}", day(n) if n != 2 else "") for n in (1, 2, 4, 3)])
    assert [e.title for e in feeds.parse(body, FEED)] == ["T1", "T2", "T4", "T3"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("oldest_first", [True, False])
def test_a_feed_over_the_limit_keeps_its_newest_entries(kind, oldest_first, monkeypatch):
    monkeypatch.setattr(feeds, "ENTRIES_MAX", 4)
    days = sorted(range(1, 21), reverse=not oldest_first)
    body = feed(kind, [(f"{SITE}{n}", f"T{n}", day(n)) for n in days])
    assert [e.title for e in feeds.parse(body, FEED)] == ["T20", "T19", "T18", "T17"]


@pytest.mark.parametrize("kind", KINDS)
def test_undated_entries_over_the_limit_come_last_in_feed_order(kind, monkeypatch):
    monkeypatch.setattr(feeds, "ENTRIES_MAX", 4)
    undated = [(f"{SITE}u{n}", f"U{n}", "") for n in range(6)]
    assert [e.title for e in feeds.parse(feed(kind, undated), FEED)] == ["U0", "U1", "U2", "U3"]
    mixed = undated + [(SITE + "1", "T1", day(1)), (SITE + "2", "T2", day(2))]
    assert [e.title for e in feeds.parse(feed(kind, mixed), FEED)] == ["T2", "T1", "U0", "U1"]


@pytest.mark.parametrize("kind", KINDS)
def test_the_parser_cap_is_reported_even_if_no_item_is_recent(kind, settings, db, monkeypatch):
    monkeypatch.setattr(feeds, "ENTRIES_MAX", 2)
    sid = data.source(db, url=FEED)
    old = "2001-01-01T00:00:00Z"
    body = feed(kind, [("one", "One", old), ("two", "Two", old), ("three", "Three", "")])
    s = settings()
    reader = fetch.Reader(s, opener=lambda *_: data.Resp(body, {"ETag": "v1"}))
    fetch.run(db, s, reader=reader)
    row = db.one("SELECT capped, etag FROM sources WHERE id = ?", sid)
    assert "newest 2 feed entries" in row["capped"]
    assert row["etag"] == "v1"
    assert not db.all("SELECT id FROM items WHERE source_id = ?", sid)


def test_a_read_of_a_feed_over_the_limit_still_stores_the_newest(settings, db, monkeypatch):
    s = settings()
    sid = data.source(db, url=FEED)
    now = runs.parse(runs.now())
    dates = [(now - dt.timedelta(minutes=n)).strftime("%Y-%m-%dT%H:%M:%SZ") for n in range(200)]
    entries = [(f"{SITE}{n}", f"T{n}", when) for n, when in enumerate(dates)]
    body = feed("rss", entries[::-1])  # the oldest first
    monkeypatch.setattr(feeds, "ENTRIES_MAX", 2 * fetch.PER_READ)
    fetch.run(db, s, reader=fetch.Reader(s, opener=lambda _r, _t: data.Resp(body)))
    rows = db.all("SELECT title FROM items WHERE source_id = ? ORDER BY id", sid)
    assert [r["title"] for r in rows] == [f"T{n}" for n in range(fetch.PER_READ)]


def test_selection_starts_before_all_candidates_are_collected(monkeypatch):
    monkeypatch.setattr(feeds, "ENTRIES_MAX", 3)
    dated = []

    def candidates():
        for n in range(20):
            if n > feeds.ENTRIES_MAX:
                assert dated
            yield n

    def when(n):
        dated.append(n)
        return day(n % 2 + 1)

    # Equal dates keep their feed order.
    chosen, capped = feeds._newest(candidates(), when)  # pylint: disable=protected-access
    assert chosen == [1, 3, 5] and capped


def test_the_limit_is_far_above_what_a_read_stores():
    assert feeds.ENTRIES_MAX >= 100 * fetch.PER_READ
