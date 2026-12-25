"""Feed parsing in four formats, conditional GET, a failing source and the read caps."""

import json
import threading
import time
import urllib.error

import pytest
from briefing import feeds, fetch
from briefing.feeds import FeedError
from fieldkit import net

from . import data


def test_rss_keeps_web_links_and_plain_text():
    got = feeds.parse(data.RSS, "https://news.example/feed")
    assert len(got) == 1  # the javascript: link is dropped
    e = got[0]
    assert e.title == "Widgetd 4.2 fixes a critical flaw & more"
    assert e.text == "Widgetd 4.2 is out."
    assert e.author == "A. Writer"
    assert e.published == "2026-12-09 07:00:00"  # +0100 moved to UTC


def test_atom_resolves_relative_links():
    (e,) = feeds.parse(data.ATOM, "https://atom.example/feed.xml")
    assert e.url == "https://atom.example/posts/2"
    assert e.guid == "urn:example:2" and e.author == "B. Author"
    assert e.published == "2026-12-09 07:30:00"


def test_rdf():
    (e,) = feeds.parse(data.RDF, "https://rdf.example/")
    assert e.url == "https://rdf.example/3" and e.guid == "https://rdf.example/3"
    assert e.published == "2026-12-09 06:00:00"


def test_json_feed_drops_script_and_linkless_items():
    (e,) = feeds.parse(data.JSONFEED, "https://json.example/")
    assert e.text == "Hello world"
    assert e.author == "C. Poster"


@pytest.mark.parametrize("body", [b"<html><body>hi</body></html>", b"not xml", b'{"a": 1}'])
def test_not_a_feed(body):
    with pytest.raises(FeedError):
        feeds.parse(body)


def test_entities_refused():
    body = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel></channel></rss>'
    with pytest.raises(FeedError):
        feeds.parse(body)


def test_conditional_get_sends_validators_and_reads_304():
    sent = {}

    def opener(req, _timeout):
        sent.update(req.headers)
        raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, None)

    got = feeds.fetch("https://news.example/feed", '"v1"', "Wed, 09 Dec 2026 08:00:00 GMT", opener)
    assert got.body is None and got.etag == '"v1"'
    assert sent["If-none-match"] == '"v1"'
    assert sent["If-modified-since"] == "Wed, 09 Dec 2026 08:00:00 GMT"


def test_fetch_keeps_new_validators():
    def opener(_req, _timeout):
        return data.Resp(data.RSS, {"ETag": '"v2"', "Last-Modified": "Thu"})

    got = feeds.fetch("https://news.example/feed", opener=opener)
    assert got.body == data.RSS and got.etag == '"v2"' and got.modified == "Thu"


def test_fetch_refuses_other_schemes():
    with pytest.raises(FeedError):
        feeds.fetch("file:///etc/passwd")


def test_error_text_never_carries_the_address():
    def opener(req, _t):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    with pytest.raises(FeedError) as e:
        feeds.fetch("https://news.example/feed?key=secretvalue", opener=opener)
    assert str(e.value) == "HTTP 403"


class Failing:
    def read(self, _src):
        raise FeedError("HTTP 500")


class Fine:
    def __init__(self, made):
        self.made = made

    def read(self, _src):
        return self.made, '"e"', None


def test_failing_source_keeps_its_error_and_count(settings, db):
    s = settings()
    sid = data.source(db)
    for _ in range(2):
        fetch.run(db, s, reader=Failing())
    row = db.one("SELECT * FROM sources WHERE id = ?", sid)
    assert row["last_error"] == "HTTP 500" and row["fail_count"] == 2
    run = db.one("SELECT * FROM fetch_runs ORDER BY id DESC LIMIT 1")
    assert run["status"] == "failed"
    fetch.run(db, s, reader=Fine(data.entries(2)))
    row = db.one("SELECT * FROM sources WHERE id = ?", sid)
    assert row["last_error"] is None and row["fail_count"] == 0 and row["etag"] == '"e"'


def test_feeds_are_read_together_and_stored_in_their_own_order(settings, db):
    s = settings()
    first = data.source(db)
    data.source(db, "Other", "https://other.example/feed")
    other_read = threading.Event()

    class Together:
        def read(self, src):
            if src["id"] == first and not other_read.wait(2):  # answers only while Other is read
                raise FeedError("read alone")
            other_read.set()
            return data.entries(1, prefix=f"S{src['id']}"), None, None

    run_id = fetch.run(db, s, reader=Together())
    rows = db.all("SELECT * FROM fetch_run_sources WHERE run_id = ? ORDER BY rowid", run_id)
    assert [(r["name"], r["count"], r["error"]) for r in rows[:2]] == [
        (f"Example News (#{first})", 1, None),
        (f"Other (#{first + 1})", 1, None),
    ]


def test_a_fetch_reads_no_more_than_four_feeds_ahead_of_the_one_it_stores(settings, db):
    s = settings()
    for n in range(12):
        data.source(db, f"Feed {n}", f"https://f{n}.example/feed")
    begun, ahead = [], []

    class Counting:
        def read(self, src):
            begun.append(src["id"])
            stored = db.one("SELECT COUNT(*) AS n FROM fetch_run_sources")["n"]
            ahead.append(len(begun) - stored)
            return data.entries(1, prefix=f"S{src['id']}"), None, None

    fetch.run(db, s, reader=Counting())
    assert len(begun) == 12 and max(ahead) <= fetch.AT_ONCE


def test_partial_when_one_of_two_fails(settings, db):
    s = settings()
    data.source(db)
    data.source(db, "Other", "https://other.example/feed")

    class Half:
        def read(self, src):
            if src["id"] == 1:
                raise FeedError("HTTP 500")
            return data.entries(1), None, None

    fetch.run(db, s, reader=Half())
    assert db.one("SELECT status FROM fetch_runs")["status"] == "partial"


def test_items_are_not_stored_twice(settings, db):
    s = settings()
    data.source(db)
    fetch.run(db, s, reader=Fine(data.entries(3)))
    fetch.run(db, s, reader=Fine(data.entries(3)))
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == 3


def dated(n, days_ago):
    import datetime as dt

    from fieldkit import runs

    out = data.entries(n, prefix=f"D{days_ago}")
    at = (runs.parse(runs.now()) - dt.timedelta(days=days_ago)).strftime(runs.FORMAT)
    for e in out:
        e.published = at
    return out


def test_every_read_keeps_only_recent_items(settings, db):
    import datetime as dt

    from fieldkit import runs

    s = settings()
    sid = data.source(db)
    now = runs.parse(runs.now())
    feed = data.entries(100, "Span")  # 100 entries over 60 days, newest first
    for k, e in enumerate(feed):
        e.published = (now - dt.timedelta(hours=k * 14.4 + 0.5)).strftime(runs.FORMAT)
    recent = sum(1 for k in range(100) if k * 14.4 + 0.5 < s.max_age_days * 24)
    assert recent == 5
    fetch.run(db, s, reader=Fine(feed))
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == recent
    fetch.run(db, s, reader=Fine(feed))  # the second read must not reach back for the rest
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == recent
    fetch.run(db, s, reader=Fine(dated(2, 30)))  # old entries are never stored
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == recent
    assert db.one("SELECT capped FROM sources WHERE id = ?", sid)["capped"] in (None, "")


def test_undated_entries_ten_new_a_read(settings, db):
    s = settings()
    data.source(db)
    first = data.entries(25, "Undated", dated=False)
    fetch.run(db, s, reader=Fine(first))
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == fetch.UNDATED
    assert {r["guid"] for r in db.all("SELECT guid FROM items")} == {
        e.guid for e in first[: fetch.UNDATED]
    }
    sid = db.one("SELECT id FROM sources")["id"]
    assert "undated" in db.one("SELECT capped FROM sources WHERE id = ?", sid)["capped"]
    # no validator is kept while entries wait, or an unchanged feed would answer 304 for good
    assert db.one("SELECT etag FROM sources WHERE id = ?", sid)["etag"] is None
    fetch.run(db, s, reader=Fine(first))  # seen ones are not counted, unseen ones come next
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == 2 * fetch.UNDATED
    fetch.run(db, s, reader=Fine(first))  # the last five: nothing waits, the validator is kept
    assert db.one("SELECT etag FROM sources WHERE id = ?", sid)["etag"] == '"e"'
    # the cap note is only for unseen entries left out
    assert fetch.store(db, sid, first[: 2 * fetch.UNDATED]) == (0, "")
    other = data.source(db, "Other", "https://other.example/feed")
    assert fetch.store(db, other, first[: fetch.UNDATED]) == (fetch.UNDATED, "")


def test_max_age_is_a_setting(monkeypatch):
    from briefing import config

    monkeypatch.setenv("BRIEFING_MAX_AGE_DAYS", "7")
    assert config.load().max_age_days == 7
    monkeypatch.delenv("BRIEFING_MAX_AGE_DAYS")
    assert config.load().max_age_days == config.MAX_AGE_DAYS == 3


def test_one_read_stores_at_most_sixty_newest_first(settings, db):
    s = settings()
    sid = data.source(db)
    fetch.store(db, sid, data.entries(1, "Old"))  # not a first read any more
    fetch.run(db, s, reader=Fine(dated(70, 1) + dated(5, 0)))
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == 1 + fetch.PER_READ
    # the five newest were among those stored
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE guid LIKE 'D0-%'")["n"] == 5
    assert "newest 60" in db.one("SELECT capped FROM sources WHERE id = ?", sid)["capped"]


def test_feed_size_cap():
    big = b"x" * (feeds.FEED_MAX + 1)
    with pytest.raises(FeedError, match="size limit"):
        feeds.fetch("https://news.example/feed", opener=lambda _r, _t: data.Resp(big))
    assert feeds.FEED_MAX >= 12_000_000 > feeds.PAGE_MAX


def test_a_feed_has_a_time_limit(monkeypatch):
    slow = data.Slow(monkeypatch, b"x" * 1000)
    with pytest.raises(FeedError, match="TimeoutError"):
        feeds.fetch("https://news.example/feed", opener=lambda _r, _t: slow)
    assert slow.now == feeds.SECONDS + 1  # given up at once, not at the end of the body


def test_a_slow_feed_within_the_time_limit_is_read_whole(monkeypatch):
    slow = data.Slow(monkeypatch, b"x" * (feeds.SECONDS - 1))
    got = feeds.fetch("https://news.example/feed", opener=lambda _r, _t: slow)
    assert got.body == b"x" * (feeds.SECONDS - 1)


def test_a_picture_has_a_time_limit_and_the_next_one_is_tried(monkeypatch):
    slow = data.Slow(monkeypatch, b"x" * 1000)
    there = {"https://slow.example/a.png": slow, "https://news.example/b.png": data.Resp(b"fine")}
    monkeypatch.setattr(net, "open_public", lambda url, **_k: there[url])
    assert feeds.picture(list(there)) == b"fine"
    assert slow.now == feeds.SECONDS + 1
    assert feeds.picture(["https://slow.example/a.png"]) == b""


def test_a_body_is_cut_at_its_size_limit():
    assert feeds.body_of(data.Resp(b"x" * 100_000), 70_000) == b"x" * 70_000


def test_a_source_deleted_mid_fetch_is_skipped_and_the_rest_go_on(settings, db):
    s = settings()
    gone = data.source(db)
    kept = data.source(db, "Other", "https://other.example/feed")

    class Deleting:
        def read(self, src):
            if src["id"] == gone:  # deleted on the Sources page while its feed was read
                db.run("DELETE FROM sources WHERE id = ?", gone)
            return data.entries(1, prefix=f"S{src['id']}"), None, None

    run_id = fetch.run(db, s, reader=Deleting())
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE source_id = ?", kept)["n"] == 1
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE source_id = ?", gone)["n"] == 0
    names = [
        r["name"] for r in db.all("SELECT name FROM fetch_run_sources WHERE run_id = ?", run_id)
    ]
    assert any("removed" in n for n in names)
    assert db.one("SELECT status FROM fetch_runs")["status"] == "success"


def test_an_unexpected_error_in_one_source_does_not_stop_the_others(settings, db, monkeypatch):
    s = settings()
    first = data.source(db)
    data.source(db, "Other", "https://other.example/feed")
    real = fetch.store

    def store(db, source_id, *a):
        if source_id == first:
            raise RuntimeError("boom")
        return real(db, source_id, *a)

    monkeypatch.setattr(fetch, "store", store)
    fetch.run(db, s, reader=Fine(data.entries(1)))
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == 1
    assert db.one("SELECT status FROM fetch_runs")["status"] == "partial"


def test_a_guid_is_a_link_only_when_absolute_and_not_marked_otherwise():
    body = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Opaque</title><guid isPermaLink="false">opaque-1</guid></item>
<item><title>Relative</title><guid>posts/2</guid></item>
<item><title>Not a permalink</title><guid isPermaLink="false">https://news.example/3</guid></item>
<item><title>Permalink</title><guid>https://news.example/4</guid></item>
</channel></rss>"""
    got = feeds.parse_xml(body, "https://news.example/feed")
    assert [(e.title, e.url) for e in got] == [("Permalink", "https://news.example/4")]
    atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title>Id only</title><id>https://news.example/5</id></entry></feed>"""
    assert feeds.parse_xml(atom, "https://news.example/feed") == []


def test_atom_xml_base_is_inherited():
    body = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://blog.example/news/"><title>A</title>
<entry xml:base="2026/"><title>One</title><link href="one"/></entry>
<entry><title>Two</title><link xml:base="https://other.example/x/" href="two"/></entry>
<entry><title>Three</title><link href="three"/></entry>
</feed>"""
    got = [e.url for e in feeds.parse_xml(body, "https://feeds.example/atom")]
    assert got == [
        "https://blog.example/news/2026/one",
        "https://other.example/x/two",
        "https://blog.example/news/three",
    ]


def test_links_resolve_against_the_address_after_a_redirect(settings, db):
    s = settings()
    data.source(db, url="https://old.example/feed")
    atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title>Moved</title><id>urn:x:1</id><link href="posts/1"/></entry></feed>"""

    class Moved(data.Resp):
        def geturl(self):
            return "https://new.example/blog/feed"

    reader = fetch.Reader(s, opener=lambda _r, _t: Moved(atom))
    fetch.run(db, s, reader=reader)
    assert db.one("SELECT url FROM items")["url"] == "https://new.example/blog/posts/1"


def test_plain_text_fields_keep_their_angle_brackets():
    jf = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "items": [
                {
                    "id": "1",
                    "url": "https://json.example/1",
                    "title": "Why List<T> beats arrays",
                    "content_text": "Use a < b and Map<K, V>.",
                }
            ],
        }
    ).encode()
    (e,) = feeds.parse(jf, "https://json.example/")
    assert e.title == "Why List<T> beats arrays" and e.text == "Use a < b and Map<K, V>."
    atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title type="text">Generic List&lt;T&gt;</title><link href="https://a.example/1"/>
<summary type="html">&lt;p&gt;Hello &lt;b&gt;there&lt;/b&gt;&lt;/p&gt;</summary></entry>
<entry><title>Default &lt;tag&gt; text</title><link href="https://a.example/2"/>
<content type="text">x &lt;y&gt; z</content></entry></feed>"""
    one, two = feeds.parse(atom, "https://a.example/feed")
    assert one.title == "Generic List<T>" and one.text == "Hello there"
    assert two.title == "Default <tag> text" and two.text == "x <y> z"
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>R</title>
<item><title>Vector&lt;int&gt; &amp;amp; more</title><link>https://r.example/1</link></item>
<item><title>A &lt;b&gt;bold&lt;/b&gt; claim</title><link>https://r.example/2</link></item>
</channel></rss>"""
    one, two = feeds.parse(rss, "https://r.example/feed")
    assert one.title == "Vector<int> & more" and two.title == "A bold claim"


def test_atom_xhtml_blocks_keep_apart():
    atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title>X</title><link href="https://a.example/1"/><content type="xhtml">
<div xmlns="http://www.w3.org/1999/xhtml"><p>Alpha</p><p>Beta <b>bold</b>ly</p><ul><li>One</li><li>Two</li></ul></div>
</content></entry></feed>"""
    (e,) = feeds.parse(atom, "https://a.example/feed")
    assert e.text == "Alpha Beta boldly One Two"


def quick(call, *args):
    """What ``call`` answers, which must take little processor time. The work takes well under a
    second; the limit is generous, and waiting for a busy machine does not count."""
    began = time.thread_time()
    got = call(*args)
    assert time.thread_time() - began < 5
    return got


def rss(title, description):
    return f"""<?xml version="1.0"?><rss version="2.0"><channel><title>R</title>
<item><title><![CDATA[{title}]]></title><link>https://r.example/1</link>
<description><![CDATA[{description}]]></description></item></channel></rss>""".encode()


def test_a_long_title_of_unclosed_tags_is_read_quickly():
    title = "Widgets " + "<a " * 70_000
    (e,) = quick(feeds.parse, rss(title, "Hello"), "https://r.example/feed")
    assert e.title.startswith("Widgets") and len(e.title) <= feeds.TITLE_MAX
    assert e.text == "Hello"
    assert quick(feeds.TITLE_TAG.search, title) is None  # the pattern alone, on uncut text


def test_a_long_description_of_unclosed_tags_is_read_quickly():
    # with a number this long, the text is made without the HTML parser
    number = "&#" + "1" * 5000 + ";"
    text = "Hello <b>there</b> " + number + "<" * 150_000
    (e,) = quick(feeds.parse, rss("Widgets", text), "https://r.example/feed")
    assert e.text.startswith("Hello there") and len(e.text) <= feeds.TEXT_MAX


def test_a_long_article_with_much_markup_keeps_its_words():
    part = '<p class="story"><span>Some words</span> <a href="https://r.example/2">here</a></p>'
    description = part * 2000
    assert 20 * feeds.TEXT_MAX < len(description) < feeds.HTML_MAX
    title = "<b>" + "&#8217;" * feeds.TITLE_MAX + "</b>"  # every character written as an entity
    (e,) = feeds.parse(rss(title, description), "https://r.example/feed")
    assert e.text == ("Some words here " * 2000)[: feeds.TEXT_MAX]
    assert e.title == "\u2019" * feeds.TITLE_MAX


def test_only_the_start_of_a_very_long_text_is_read():
    assert feeds.plain("<i></i>" * feeds.HTML_MAX + "late") == ""
    title = "Early" + " " * feeds.TITLE_HTML_MAX + "late"
    (e,) = feeds.parse(rss(title, "Hello"), "https://r.example/feed")
    assert e.title == "Early"
