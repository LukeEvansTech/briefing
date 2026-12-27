"""Limits on JSON Feed size and on XML elements, depth, names and the size of a tag."""

import pytest
from briefing import feeds, fetch
from briefing.feeds import FeedError

from . import data

SITE = "https://count.example/"
ATOM = 'xmlns="http://www.w3.org/2005/Atom"'
ITEM = f"<item><title>T</title><link>{SITE}1</link></item>"  # 3 elements
AROUND = 2  # rss and channel


def rss(inside, attrs=""):
    return f'<rss version="2.0"{attrs}><channel>{inside}</channel></rss>'.encode()


def titles(body):
    return [e.title for e in feeds.parse(body, SITE)]


def test_a_parser_without_the_deferral_switch_still_counts(monkeypatch):
    parser = feeds.expat.ParserCreate()

    class Earlier:
        def __getattr__(self, name):
            if name == "SetReparseDeferralEnabled":
                raise AttributeError(name)
            return getattr(parser, name)

        def __setattr__(self, name, value):
            setattr(parser, name, value)

    monkeypatch.setattr(feeds.expat, "ParserCreate", Earlier)
    monkeypatch.setattr(feeds, "ELEMENTS_MAX", AROUND)
    with pytest.raises(FeedError, match="limit on elements"):
        feeds.parse(rss(ITEM), SITE)


def test_a_feed_is_read_up_to_the_limit_on_elements(monkeypatch):
    monkeypatch.setattr(feeds, "ELEMENTS_MAX", AROUND + 3 * 4)
    assert titles(rss(ITEM * 4)) == ["T"] * 4
    with pytest.raises(FeedError, match="^feed over the limit on elements$"):
        feeds.parse(rss(ITEM * 4 + "<ttl/>"), SITE)


def test_a_feed_is_read_up_to_the_limit_on_depth():
    def nested(depth):
        extra = depth - AROUND
        return rss(ITEM + "<b>" * extra + "</b>" * extra + ITEM)

    assert titles(nested(feeds.DEPTH_MAX)) == ["T", "T"]
    with pytest.raises(FeedError, match="elements inside elements"):
        feeds.parse(nested(feeds.DEPTH_MAX + 1), SITE)


def test_an_article_nested_to_the_limit_keeps_its_words():
    deep = feeds.DEPTH_MAX - 3  # feed, entry and content
    words = "<div>" * deep + "Deep words" + "</div>" * deep
    body = f"""<feed {ATOM}><entry><title>T</title><link href="1"/>
<content type="xhtml">{words}</content></entry></feed>"""
    assert [e.text for e in feeds.parse(body.encode(), SITE)] == ["Deep words"]


@pytest.mark.parametrize("inside", ["<x:{}/>", '<x:a x:{}=""/>'])
def test_a_name_is_measured_with_its_namespace(inside):
    space = "urn:" + "s" * 500
    room = feeds.NAME_MAX - len(space) - len("x:")
    declared = f' xmlns:x="{space}"'
    assert titles(rss(ITEM + inside.format("n" * room), declared)) == ["T"]
    with pytest.raises(FeedError, match="length of a name"):
        feeds.parse(rss(ITEM + inside.format("n" * (room + 1)), declared), SITE)


def test_different_names_are_counted_and_the_same_ones_are_not(monkeypatch):
    monkeypatch.setattr(feeds, "NAMES_MAX", 10)
    # rss, version, channel, item, title and link, so four are left
    four = '<a/><b c=""/><d/>'
    assert titles(rss(ITEM * 50 + four * 50)) == ["T"] * 50
    with pytest.raises(FeedError, match="different names"):
        feeds.parse(rss(ITEM + four + "<f/>"), SITE)


def test_a_name_counts_once_for_each_namespace_it_is_in(monkeypatch):
    monkeypatch.setattr(feeds, "NAMES_MAX", 20)
    same = '<x:a xmlns:x="urn:one"/>'
    assert titles(rss(ITEM + same * 50)) == ["T"]
    with pytest.raises(FeedError, match="different names"):
        feeds.parse(rss("".join(f'<x:a xmlns:x="urn:{n}"/>' for n in range(20))), SITE)


def test_a_namespace_ends_with_the_element_that_declares_it():
    counts = feeds._Counts()  # pylint: disable=protected-access
    counts.read(b'<r xmlns="urn:1"><a xmlns="urn:2"><b/></a><b/></r>')
    assert {n for n in counts.names if n[1] in "ab"} == {
        ("urn:2", "a"),
        ("urn:2", "b"),
        ("urn:1", "b"),
    }


@pytest.mark.parametrize("offset", [0, 1, 8, 22])
@pytest.mark.parametrize("markup", ['<image url="{}"/>', "<!--{}-->"])
def test_the_last_byte_of_a_tag_counts_in_every_piece(monkeypatch, offset, markup):
    monkeypatch.setattr(feeds, "PIECE", 23)
    monkeypatch.setattr(feeds, "MARKUP_MAX", 96)
    room = feeds.MARKUP_MAX - len(markup.format(""))
    before = " " * offset
    assert titles(rss(before + markup.format("x" * room) + ITEM)) == ["T"]
    with pytest.raises(FeedError, match="size of a tag"):
        feeds.parse(rss(before + markup.format("x" * (room + 1)) + ITEM), SITE)


@pytest.mark.parametrize("markup", ['<image url="{}"/>', "<!--{}-->"])
def test_a_tag_or_comment_has_a_size_limit(markup):
    picture = "x" * 2_000_000  # 1.5 MB in base64
    assert titles(rss(markup.format(picture) + ITEM)) == ["T"]
    with pytest.raises(FeedError, match="size of a tag"):
        feeds.parse(rss(markup.format("x" * (feeds.MARKUP_MAX + feeds.PIECE)) + ITEM), SITE)


@pytest.mark.parametrize("text", ["word ", "line\n", "&lt;p&gt;"])
@pytest.mark.parametrize("around", ["{}", "<![CDATA[{}]]>"])
def test_text_is_no_part_of_a_tag(text, around):
    long = around.format(text * (2 * feeds.MARKUP_MAX // len(text)))
    assert titles(rss(f"<description>{long}</description>{ITEM}")) == ["T"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_a_feed_that_declares_entities_is_refused_in_any_encoding(encoding):
    body = '<!DOCTYPE rss [<!ENTITY a "aaaa">]>' + rss(ITEM).decode()
    with pytest.raises(FeedError, match="declares entities"):
        feeds.parse(body.encode(encoding), SITE)


def test_a_document_type_is_read_unless_it_gives_attributes_a_value():
    old = '<!DOCTYPE rss PUBLIC "-//Example//DTD RSS 0.91//EN" "https://dtd.example/rss.dtd">'
    assert titles(old.encode() + rss(ITEM)) == ["T"]
    kind = "<!DOCTYPE rss [<!ATTLIST item lang CDATA {}>]>"
    assert titles(kind.format("#IMPLIED").encode() + rss(ITEM)) == ["T"]
    with pytest.raises(FeedError, match="declares attribute values"):
        feeds.parse(kind.format('"en"').encode() + rss(ITEM), SITE)


@pytest.mark.parametrize(
    "body",
    [
        rss(ITEM)[:-3],  # cut off
        rss(ITEM) + b"more",
        rss(ITEM + "<x:a/>"),  # a prefix nothing declares
        rss(ITEM + "&nbsp;"),
        rss(ITEM + "</b>"),
    ],
)
def test_xml_that_does_not_parse_says_so(body):
    with pytest.raises(FeedError, match="the XML does not parse"):
        feeds.parse(body, SITE)


def test_a_large_rich_feed_keeps_every_entry_in_order():
    spaces = "".join(f' xmlns:{p}="http://{p}.example/ns/1.0/"' for p in ("dc", "media", "content"))
    rich = "".join(f"<media:thumbnail url='{SITE}{n}.jpg' width='{n}'/>" for n in range(12))
    rich += "".join(f"<category>Kind {n}</category>" for n in range(12))
    rich += "<content:encoded><![CDATA[<p>Some <b>words</b></p>]]></content:encoded>"
    items = "".join(
        f"<item><title>T{n} &amp; more</title><link>{SITE}{n}</link><guid>g{n}</guid>"
        f"<dc:creator>A. Writer</dc:creator>{rich}</item>"
        for n in range(5000)
    )
    body = rss(items, spaces)
    assert 5_000_000 < len(body) < feeds.FEED_MAX
    got = feeds.parse(body, SITE)
    assert [(e.guid, e.url, e.title, e.text, e.author) for e in got] == [
        (f"g{n}", f"{SITE}{n}", f"T{n} & more", "Some words", "A. Writer") for n in range(5000)
    ]


def test_the_limits_leave_room_for_the_largest_feeds():
    assert feeds.ELEMENTS_MAX >= 50 * feeds.ENTRIES_MAX
    assert feeds.ELEMENTS_MAX * len("<title>T</title>") >= 8_000_000


def test_a_refused_feed_shows_its_limit_and_stores_nothing(settings, db, monkeypatch):
    monkeypatch.setattr(feeds, "ELEMENTS_MAX", 4)
    s = settings()
    sid = data.source(db)
    reader = fetch.Reader(s, opener=lambda _r, _t: data.Resp(rss(ITEM)))
    fetch.run(db, s, reader=reader)
    row = db.one("SELECT last_error FROM sources WHERE id = ?", sid)
    assert row["last_error"] == "feed over the limit on elements"
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == 0
    said = "\n".join(fetch.dry_run(db, s, reader=reader))
    assert said.endswith(": FAILED (feed over the limit on elements)")


def test_json_size_is_checked_before_decoding(monkeypatch):
    at_limit = data.JSONFEED.ljust(feeds.JSON_MAX)
    assert titles(at_limit) == titles(data.JSONFEED)
    assert titles(rss(ITEM + " " * feeds.JSON_MAX)) == ["T"]

    def unexpected_decode(_body):
        pytest.fail("JSON decoding started")

    monkeypatch.setattr(feeds.json, "loads", unexpected_decode)
    with pytest.raises(FeedError, match="JSON Feed over the size limit"):
        feeds.parse(at_limit + b" ", SITE)


def test_a_large_json_feed_records_the_reason(settings, db):
    s = settings()
    sid = data.source(db)
    body = data.JSONFEED.ljust(feeds.JSON_MAX + 1)
    reader = fetch.Reader(s, opener=lambda _r, _t: data.Resp(body))
    fetch.run(db, s, reader=reader)
    row = db.one("SELECT last_error FROM sources WHERE id = ?", sid)
    assert row["last_error"] == "JSON Feed over the size limit"
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == 0
