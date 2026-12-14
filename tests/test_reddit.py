"""Reddit through a stand-in transport: no network, no real credentials."""

import secrets

import pytest
from briefing import fetch, reddit
from briefing.feeds import FeedError

from . import data


def listing(*posts):
    return {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": p} for p in posts]}}


class Transport:
    def __init__(self, token=None, top=None):
        self.calls = []
        self.token = token if token is not None else {"access_token": "t", "expires_in": 3600}
        self.top = top

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return self.token if url == reddit.TOKEN_URL else self.top


def test_top_posts_use_permalink_and_selftext():
    t = Transport(
        top=listing(
            {
                "name": "t3_a",
                "permalink": "/r/example/comments/a/x/",
                "title": "Self post",
                "selftext": "Body text",
                "author": "someone",
                "created_utc": 1765263600,
            },
            {
                "name": "t3_b",
                "permalink": "/r/example/comments/b/y/",
                "title": "Link post",
                "selftext": "",
                "url": "https://elsewhere.example/story",
            },
        )
    )
    r = reddit.Reddit("id", secrets.token_hex(8), secrets.token_hex(8), transport=t)
    got = r.top("example", 5)
    assert [e.url for e in got] == [
        "https://www.reddit.com/r/example/comments/a/x/",
        "https://www.reddit.com/r/example/comments/b/y/",
    ]
    assert got[0].text == "Body text" and got[1].text == "https://elsewhere.example/story"
    _method, url, kw = t.calls[1]
    assert url == "https://oauth.reddit.com/r/example/top"
    assert kw["params"]["t"] == "day" and kw["params"]["limit"] == 5 and kw["bearer"] == "t"
    r.top("example", 5)
    assert sum(1 for c in t.calls if c[1] == reddit.TOKEN_URL) == 1  # token reused


def test_refused_token_names_only_the_code():
    secret = secrets.token_hex(8)
    t = Transport(token={"error": "invalid_grant", "message": secret})
    with pytest.raises(FeedError) as e:
        reddit.Reddit("id", secret, secret, transport=t).top("example", 5)
    assert "invalid_grant" in str(e.value) and secret not in str(e.value)


def test_a_posts_picture_is_its_preview_at_mail_width_or_its_gallerys_first():
    def size(width, name):
        return {"url": f"https://preview.example/{name}.jpg?s=1&w={width}", "width": width}

    sizes = [size(320, "small"), size(640, "mid"), size(960, "big")]
    post = {"preview": {"images": [{"source": size(4000, "full"), "resolutions": sizes}]}}
    assert reddit.picture(post) == "https://preview.example/mid.jpg?s=1&w=640"
    small = {"preview": {"images": [{"source": size(400, "full"), "resolutions": sizes[:1]}]}}
    assert reddit.picture(small) == "https://preview.example/full.jpg?s=1&w=400"
    shots = {n: {"s": {"u": f"https://i.example/{n}.jpg", "x": 800}} for n in ("a", "b")}
    gallery = {"media_metadata": shots, "gallery_data": {"items": [{"media_id": "b"}]}}
    assert reddit.picture(gallery) == "https://i.example/b.jpg"  # the one it opens with
    assert reddit.picture({"media_metadata": shots}) == ""  # no order given: no guess
    # not https, not an address, or no picture at all: nothing
    for bad in (
        {
            "preview": {
                "images": [{"source": {"url": "http://preview.example/x.jpg", "width": 900}}]
            }
        },
        {"preview": {"images": [{"source": {"url": "javascript:alert(1)", "width": 900}}]}},
        {"preview": "no", "media_metadata": ["no"], "gallery_data": {"items": ["no"]}},
        {"media_metadata": {"a": {}}, "gallery_data": {"items": [{"media_id": ["a"]}]}},
        {},
    ):
        assert reddit.picture(bad) == ""
    listed = reddit.listing(
        {
            "data": {
                "children": [{"kind": "t3", "data": {"permalink": "/r/e/comments/a/x/", **post}}]
            }
        }
    )
    assert listed[0].picture == "https://preview.example/mid.jpg?s=1&w=640"


def test_error_body_is_not_an_empty_subreddit():
    with pytest.raises(FeedError):
        reddit.listing({"error": 403})


@pytest.mark.parametrize("name", ["r/ok_name", "r/ab"])
def test_subreddit_names(name):
    assert reddit.subreddit(name) == name[2:]


@pytest.mark.parametrize("name", ["example", "r/../x", "https://reddit.com/r/x", "r/a"])
def test_bad_subreddit_names(name):
    with pytest.raises(FeedError):
        reddit.subreddit(name)


def test_reddit_sources_skipped_without_credentials(settings, db):
    s = settings()
    data.source(db, "A sub", "r/example", kind="reddit")
    assert fetch.sources(db, s) == []


def test_reddit_is_read_once_for_each_edition(settings, db):
    import datetime as dt

    def setup(editions="15 6 * * *", fetches="7 * * * *", tz="UTC"):
        return settings(
            REDDIT_CLIENT_ID="id",
            REDDIT_CLIENT_SECRET=secrets.token_hex(8),
            REDDIT_REFRESH_TOKEN=secrets.token_hex(8),
            BRIEFING_EDITION_SCHEDULE=editions,
            BRIEFING_FETCH_SCHEDULE=fetches,
            BRIEFING_TZ=tz,
        )

    s = setup()
    sub = data.source(db, "A sub", "r/example", kind="reddit")
    feed = data.source(db, "A feed", "https://feed.example.test/rss")

    def read_at(day, hour, minute=7, only=None, at=None):
        now = dt.datetime(2026, 12, day, hour, minute, tzinfo=dt.timezone.utc)
        return [r["id"] for r in fetch.sources(db, at or s, only, now=now)]

    def last_ok(when):
        db.run("UPDATE sources SET last_ok = ? WHERE id = ?", when, sub)

    def built(day):
        db.run("INSERT INTO days (day, built_at, mail_state) VALUES (?, ?, 'sent')", day, day)

    # the hourly fetches read the feed; Reddit only from 04:15, two hours before the edition
    assert read_at(15, 3) == read_at(15, 4) == [feed]
    assert read_at(15, 5) == [sub, feed]
    last_ok("2026-12-15 05:08:30")  # read at 05:07: the 06:07 fetch leaves it alone
    assert read_at(15, 6) == [feed]
    built("2026-12-15")  # the edition is built: nothing more until tomorrow's window
    assert read_at(15, 12) == read_at(15, 20) == read_at(16, 4) == [feed]
    assert read_at(16, 5) == [sub, feed]
    last_ok("2026-12-14 05:08:30")  # had the 05:07 read failed, 06:07 tries again
    db.run("DELETE FROM days")
    assert read_at(15, 6) == [sub, feed]
    # down from 04:00 to 06:20: the catch-up fetch reads it before the catch-up edition
    assert read_at(15, 6, 20) == [sub, feed]
    # a second edition time in the day brings no second read
    last_ok("2026-12-15 05:08:30")
    built("2026-12-15")
    assert read_at(15, 17, at=setup("15 6,18 * * *")) == [feed]
    # a fetch once a day at 12:07, after the edition: that fetch reads it for the next one
    daily = setup(fetches="7 12 * * *")
    assert read_at(15, 12, at=daily) == [sub, feed]
    last_ok("2026-12-15 12:07:15")
    assert read_at(15, 13, at=daily) == [feed]  # read for the 16th's edition already
    built("2026-12-16")
    assert read_at(16, 12, at=daily) == [sub, feed]  # the last fetch before the 17th's
    # a 02:15 London edition the night the clocks go forward (02:15 BST is 01:15 UTC): the
    # 00:07 UTC fetch is 68 real minutes before it, so inside the window
    db.run("DELETE FROM days")
    last_ok("2026-03-27 05:08:30")
    london = setup(editions="15 2 * * *", tz="Europe/London")
    now = dt.datetime(2026, 3, 29, 0, 7, tzinfo=dt.timezone.utc)
    assert [r["id"] for r in fetch.sources(db, london, now=now)] == [sub, feed]
    # a 00:05 edition and a day left unbuilt (nothing to build): the read for tomorrow still
    # happens before midnight
    db.run("DELETE FROM days")
    last_ok("2026-12-14 22:07:30")
    assert read_at(15, 22, at=setup(editions="5 0 * * *")) == [sub, feed]
    # London, a daily 07:07 fetch and a 06:15 edition across the autumn change (a 25-hour day):
    # the 07:07 fetch on 24 October, 24 h 8 min before, is the one that reads for 25 October
    built_oct = "2026-10-24"
    built(built_oct)
    last_ok("2026-10-23 06:07:30")
    autumn = setup(fetches="7 7 * * *", tz="Europe/London")
    now = dt.datetime(2026, 10, 24, 6, 7, tzinfo=dt.timezone.utc)  # 07:07 BST
    assert [r["id"] for r in fetch.sources(db, autumn, now=now)] == [sub, feed]
    # weekday fetches at 12:07 and weekday editions: Friday's fetch reads for Monday's
    db.run("DELETE FROM days")
    built("2026-12-18")  # Friday
    last_ok("2026-12-17 12:07:30")
    weekdays = setup(editions="15 6 * * 1-5", fetches="7 12 * * 1-5")
    assert read_at(18, 12, at=weekdays) == [sub, feed]
    # tomorrow's edition built early by hand: no read for it
    db.run("DELETE FROM days")
    built("2026-12-15")
    built("2026-12-16")
    last_ok("2026-12-14 22:07:30")
    assert read_at(15, 22, at=setup(editions="5 0 * * *")) == [feed]
    # an edition schedule with no time left never stops the feeds being read
    ended = setup(editions="15 6 * * * 0 2026")
    assert feed in read_at(31, 12, at=ended)
    assert read_at(15, 12, only=sub) == [sub]  # one source asked for by name is read at any hour


def test_reddit_through_the_fetch(settings, db):
    s = settings(
        BRIEFING_EDITION_SCHEDULE="* * * * *",  # always just before an edition: Reddit is due
        REDDIT_CLIENT_ID="id",
        REDDIT_CLIENT_SECRET=secrets.token_hex(8),
        REDDIT_REFRESH_TOKEN=secrets.token_hex(8),
    )
    data.source(db, "A sub", "r/example", kind="reddit")
    t = Transport(
        top=listing({"name": "t3_a", "permalink": "/r/example/comments/a/x/", "title": "Hi"})
    )
    fetch.run(db, s, reader=fetch.Reader(s, transport=t))
    assert db.one("SELECT title FROM items")["title"] == "Hi"
