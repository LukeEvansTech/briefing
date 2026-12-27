"""Reading feeds and pages: RSS 2.0, Atom, RDF (RSS 1.0) and JSON Feed, with the standard
library only, and the plain text of an HTML page.

Everything a feed or a page says is someone else's text. Only http(s) links are kept, text is
reduced to plain words and capped, and nothing here is ever rendered as markup.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import functools
import heapq
import html
import itertools
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET  # nosec B405: expat refuses entity expansion bombs
from contextlib import suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Sequence
from xml.parsers import expat

from fieldkit import net
from fieldkit.runs import FORMAT

TEXT_MAX = 4000
TITLE_MAX = 500
# Characters of source text read to make them, markup and entities included
HTML_MAX = 50 * TEXT_MAX
TITLE_HTML_MAX = 8 * TITLE_MAX
URL_MAX = 2000  # characters of an address, after it is resolved
FEED_MAX = 12_000_000  # bytes; most feeds are small, but vendor update feeds reach 8 MB
JSON_MAX = 2_000_000  # bytes before decoding the whole JSON Feed
# Entries made from one feed, the newest of more: far above what fetch.store takes from a read, and
# an 8 MB feed holds this many only when its entries are under 800 bytes each
ENTRIES_MAX = 10_000
# What one XML feed may hold, counted while it is read (``_Counts``):
# Elements: ENTRIES_MAX entries of 50 each, where a rich entry has a few dozen. An 8 MB feed holds
# this many only when its elements take under 16 bytes each, and <title>T</title> takes 16
ELEMENTS_MAX = 500_000
# Elements inside elements: an entry's own are 5 or 6 deep; the rest is for an article written as
# elements (Atom's xhtml), where reader.DEPTH_MAX allows a whole page 100
DEPTH_MAX = 200
# Characters of one name with its namespace: the namespaces in common use are under 100
NAME_MAX = 1000
# Different names of elements and attributes: RSS, Atom and their usual extensions come to a few
# hundred, and all of HTML and SVG adds under 1,000
NAMES_MAX = 5000
# Bytes of one tag or comment: room for a picture of 1.5 MB written into its address (base64 makes
# 2 MB of it). Text between tags is no part of a tag and has only FEED_MAX
MARKUP_MAX = 2_100_000
PIECE = 65_536  # bytes given to the parser at a time
PAGE_MAX = 2_000_000
SKIP = {
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "svg",
    "template",
}


class FeedError(Exception):
    """A read that failed. The text is written here, so it is safe to store and show: it never
    carries the feed's own words, a URL path or a credential."""


@dataclass
class Entry:
    guid: str
    url: str
    title: str
    text: str = ""
    author: str = ""
    published: str | None = None  # runs.FORMAT, UTC
    picture: str = ""  # the https address of its picture, when the source names one


class Entries(list[Entry]):
    """A feed's usable entries and whether the parser left other candidates out."""

    def __init__(self, items: list[Entry | None], capped: bool) -> None:
        super().__init__(item for item in items if item)
        self.capped = capped


@dataclass
class Fetched:
    body: bytes | None  # None: not modified since the last read
    etag: str | None
    modified: str | None
    url: str = ""  # the address the body came from, after any redirect: links resolve against it


class _Text(HTMLParser):
    """Plain text of an HTML fragment."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in SKIP:
            self.skip += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP:
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        return squash(" ".join(self.parts))


def squash(text: str) -> str:
    """Whitespace collapsed and control characters dropped."""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def plain(html: str, cap: int = TEXT_MAX) -> str:
    """The words of an HTML fragment, as one line of plain text, capped. Only its first
    ``HTML_MAX`` characters are read."""
    html = (html or "")[:HTML_MAX]
    p = _Text()
    try:
        p.feed(html)
        p.close()
    except Exception:  # pylint: disable=broad-exception-caught
        return squash(re.sub(r"<[^<>]*>", " ", html))[:cap]
    return p.text()[:cap]


# HTML tags a title may carry; ``<T>`` or ``<int>`` in a title is code, not markup
TITLE_TAG = re.compile(
    r"</?(a|abbr|b|br|cite|code|del|em|i|img|ins|kbd|mark|q|s|small|span|strong|sub|sup|u)\b"
    r"[^<>]*>",
    re.I,
)


def rss_title(text: str) -> str:
    """An RSS title: RSS never says whether it holds HTML, so markup is stripped only when it
    has a real tag; otherwise it is text with its entities decoded."""
    return text if TITLE_TAG.search(text) else squash(html.unescape(text))


# Control characters and the two Unicode line breaks: no address holds one
NOT_IN_URL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def web_link(url: Any, base: str = "", *, for_base: bool = False) -> str:
    """An absolute http(s) link, or '' for anything else (``javascript:``, ``data:``), for one
    over ``URL_MAX`` and for one with a line break or another control character. A response
    address used only as a base can be longer. Its resolved links still have the limit."""
    url = url.strip() if isinstance(url, str) else ""
    if not url or (not for_base and len(url) > URL_MAX):
        return ""
    try:  # a malformed address (an unclosed "[") raises here
        full = urllib.parse.urljoin(base, url) if base else url
        parts = urllib.parse.urlsplit(full)
    except ValueError:
        return ""
    if (not for_base and len(full) > URL_MAX) or NOT_IN_URL.search(full):
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return full


def stamp(text: Any) -> str | None:
    """A feed's date (RFC 822 or ISO 8601) as UTC in ``runs.FORMAT``, or None."""
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()
    when: dt.datetime | None = None
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            when = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(dt.timezone.utc).strftime(FORMAT)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    for n in names:
        for c in el:
            if _local(c.tag) == n:
                return c
    return None


def _text(el: ET.Element, *names: str) -> str:
    c = _child(el, *names)
    return "".join(c.itertext()).strip() if c is not None else ""


def _entry(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    guid: str,
    url: str,
    title: str,
    text: str,
    author: str,
    when: Any,
    title_html: bool = True,
    text_html: bool = True,
) -> Entry | None:
    """An entry; a field marked as HTML has its markup stripped, a plain-text one is kept as
    written (``List<T>`` stays)."""
    if not url:
        return None
    title = plain(title, TITLE_MAX) if title_html else squash(title)
    return Entry(
        guid=(guid or url)[:500],
        url=url,
        title=(title or url)[:TITLE_MAX],
        text=plain(text) if text_html else squash(text)[:TEXT_MAX],
        author=plain(author, 200),
        published=stamp(when),
    )


XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def _based(el: ET.Element, base: str) -> str:
    """``base`` moved by the element's own ``xml:base``, which its children inherit. One that is
    over ``URL_MAX``, or that makes the base so, is ignored."""
    own = (el.get(XML_BASE) or "").strip()
    if not own or len(own) > URL_MAX:
        return base
    try:
        moved = urllib.parse.urljoin(base, own)
    except ValueError:  # a malformed xml:base is ignored, not fatal to the feed
        return base
    return moved if len(moved) <= URL_MAX else base


BLOCKS = {"p", "div", "br", "li", "ul", "ol", "blockquote", "pre", "tr", "td", "th", "table"}
BLOCKS |= {f"h{n}" for n in range(1, 7)}


def _words(el: ET.Element) -> str:
    """An element's text with a space after each block, so ``<p>A</p><p>B</p>`` is not "AB"."""
    parts = [el.text or ""]
    for c in el:
        parts.append(_words(c))
        if _local(c.tag) in BLOCKS:
            parts.append(" ")
        parts.append(c.tail or "")
    return "".join(parts)


def _atom(entry: ET.Element, *names: str) -> tuple[str, bool]:
    """(text, whether it is HTML) of the first of ``names``: Atom's ``type`` says; xhtml is
    already elements, so its text is plain."""
    c = _child(entry, *names)
    if c is None:
        return "", False
    return squash(_words(c)), c.get("type", "text").lower() == "html"


def _atom_link(entry: ET.Element, base: str) -> str:
    for c in entry:
        if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
            return web_link(c.get("href"), _based(c, base))
    return ""


def _newest(found: Iterable[Any], when: Callable[[Any], Any]) -> tuple[list[Any], bool]:
    """The entries and whether any were omitted. Up to ``ENTRIES_MAX``, all in order. Of more,
    the newest by their date (``when``), then those with none in feed order, as
    ``fetch.newest_first`` has them: a feed may list its oldest entry first."""
    rest = iter(found)
    first = list(itertools.islice(rest, ENTRIES_MAX + 1))
    if len(first) <= ENTRIES_MAX:
        return first, False
    # nlargest keeps feed order for equal keys and holds only a heap of the newest entries.
    chosen = heapq.nlargest(
        ENTRIES_MAX, itertools.chain(first, rest), key=lambda e: stamp(when(e)) or ""
    )
    return chosen, True


ATOM_DATE = ("published", "updated")
RSS_DATE = ("pubdate", "date", "published")


def _json_date(item: dict[str, Any]) -> Any:
    return item.get("date_published") or item.get("date_modified")


class _Counts:
    """What an XML feed holds, counted while it is read: FeedError at the first count over its
    limit. Nothing of the feed is kept but its names, so this comes before the tree is built."""

    def __init__(self) -> None:
        self.elements = 0
        self.names: set[tuple[str, str]] = set()  # (namespace, name as written)
        self.spaces: dict[str, list[str]] = {}  # prefix: the namespaces it stands for, last wins
        self.open: list[list[str]] = []  # the prefixes each open element declares

    def read(self, body: bytes) -> None:
        # A parser with no namespaces of its own gives the names as written, so ``name`` measures
        # one with its namespace before the two are ever put together
        p = expat.ParserCreate()
        # A tag is handed over with the piece that ends it. Early 3.12 has no switch.
        if hasattr(p, "SetReparseDeferralEnabled"):
            p.SetReparseDeferralEnabled(False)
        p.ordered_attributes = True
        p.StartElementHandler = self.start
        p.EndElementHandler = self.end
        p.EntityDeclHandler = self.entity
        p.AttlistDeclHandler = self.attribute
        at = start = 0
        while at < len(body):
            # Never give an unfinished tag the byte past its limit, even if that byte ends it.
            end = min(at + PIECE, start + MARKUP_MAX, len(body))
            if end == at:
                raise FeedError("feed over the limit on the size of a tag")
            p.Parse(body[at:end], False)
            at, start = end, p.CurrentByteIndex

    def start(self, tag: str, attrs: list[str]) -> None:
        self.elements += 1
        if self.elements > ELEMENTS_MAX:
            raise FeedError("feed over the limit on elements")
        if len(self.open) >= DEPTH_MAX:
            raise FeedError("feed over the limit on elements inside elements")
        declared = []
        for name, value in zip(attrs[::2], attrs[1::2]):
            if name == "xmlns" or name.startswith("xmlns:"):
                self.spaces.setdefault(name[6:], []).append(value)
                declared.append(name[6:])
        self.open.append(declared)
        for name in (tag, *attrs[::2]):
            self.name(name)

    def name(self, name: str) -> None:
        # An attribute with no prefix has no namespace: taking the default one only counts it
        # once more for each default namespace it is used under
        spaces = self.spaces.get(name.partition(":")[0] if ":" in name else "")
        space = spaces[-1] if spaces else ""
        if len(space) + len(name) > NAME_MAX:
            raise FeedError("feed over the limit on the length of a name")
        self.names.add((space, name))
        if len(self.names) > NAMES_MAX:
            raise FeedError("feed over the limit on different names")

    def end(self, _tag: str) -> None:
        for prefix in self.open.pop():
            self.spaces[prefix].pop()

    def entity(self, *_declared: Any) -> None:
        raise FeedError("not a feed: it declares entities")

    def attribute(self, *declared: Any) -> None:
        if declared[3] is not None:  # the default; a plain declaration gives none
            raise FeedError("not a feed: it declares attribute values")


def parse_xml(body: bytes, base: str) -> list[Entry]:
    if b"<!ENTITY" in body:  # no feed needs its own entities; refuse them outright
        raise FeedError("not a feed: it declares entities")
    try:
        _Counts().read(body)
        root = ET.fromstring(body)  # nosec B314: see the import
    except (expat.ExpatError, ET.ParseError):
        raise FeedError("not a feed: the XML does not parse") from None
    kind = _local(root.tag)
    out: list[Entry | None] = []
    if kind == "feed":  # Atom
        feed_base = _based(root, base)
        entries = (c for c in root if _local(c.tag) == "entry")
        chosen, capped = _newest(entries, lambda c: _text(c, *ATOM_DATE))
        for e in chosen:
            author = _child(e, "author")
            title, title_html = _atom(e, "title")
            text, text_html = _atom(e, "summary", "content")
            out.append(
                _entry(
                    _text(e, "id"),
                    _atom_link(e, _based(e, feed_base)),
                    title,
                    text,
                    _text(author, "name") if author is not None else "",
                    _text(e, *ATOM_DATE),
                    title_html,
                    text_html,
                )
            )
    elif kind in ("rss", "rdf"):
        channel = _child(root, "channel")
        holders = [root] + ([channel] if channel is not None else [])
        items = (c for h in holders for c in h if _local(c.tag) == "item")
        chosen, capped = _newest(items, lambda c: _text(c, *RSS_DATE))
        for e in chosen:
            link = web_link(_text(e, "link"), base)
            about = next((v for k, v in e.attrib.items() if _local(k) == "about"), "")
            guid = _text(e, "guid") or about
            guid_el = _child(e, "guid")
            permalink = guid_el is None or guid_el.get("isPermaLink", "true").lower() != "false"
            title = _text(e, "title")[:TITLE_HTML_MAX]
            out.append(
                _entry(
                    guid,
                    link or (web_link(guid) if permalink else ""),  # absolute only: no base
                    rss_title(title),
                    _text(e, "description", "encoded"),
                    _text(e, "creator", "author"),
                    _text(e, *RSS_DATE),
                    title_html=bool(TITLE_TAG.search(title)),
                )
            )
    else:
        raise FeedError("not a feed: no rss, rdf or feed element")
    return Entries(out, capped)


def _json_text(value: Any) -> str:
    """Replace half pairs only in the text an entry uses."""
    return str(value).encode("utf-8", "replace").decode()


def parse_json(body: bytes, base: str) -> list[Entry]:
    if len(body) > JSON_MAX:
        raise FeedError("JSON Feed over the size limit")
    try:
        data = json.loads(body)
    except ValueError:
        raise FeedError("not a feed: the JSON does not parse") from None
    if not isinstance(data, dict) or "jsonfeed.org" not in str(data.get("version", "")):
        raise FeedError("not a feed: not a JSON Feed")
    items = data.get("items")
    if not isinstance(items, list):
        raise FeedError("not a feed: a JSON Feed with no items list")
    items, capped = _newest((i for i in items if isinstance(i, dict)), _json_date)
    out: list[Entry | None] = []
    for i in items:
        authors = i.get("authors") or ([i["author"]] if isinstance(i.get("author"), dict) else [])
        name = authors[0].get("name", "") if authors and isinstance(authors[0], dict) else ""
        text = i.get("content_text") or i.get("summary") or ""
        is_html = not text  # only content_html is HTML in a JSON Feed
        text = text or i.get("content_html") or ""
        link = i.get("url") or i.get("external_url")
        out.append(
            _entry(
                _json_text(i.get("id") or ""),
                web_link(_json_text(link), base) if isinstance(link, str) else "",
                _json_text(i.get("title") or ""),
                _json_text(text),
                _json_text(name),
                _json_date(i),
                title_html=False,
                text_html=is_html,
            )
        )
    return Entries(out, capped)


def parse(body: bytes, base: str = "") -> list[Entry]:
    """The entries of a feed, whatever its format. Raises FeedError when it is not one."""
    head = body.lstrip()[:1]
    return parse_json(body, base) if head == b"{" else parse_xml(body, base)


SECONDS = 60  # a whole download: a timeout alone starts again with every byte that comes


def body_of(r: Any, limit: int, seconds: float = SECONDS) -> bytes:
    """Up to ``limit`` bytes of an open response, or TimeoutError when it takes too long. The
    ``deadline`` given to ``net.open_public`` covers what comes before the body as well."""
    out, end = bytearray(), time.monotonic() + seconds
    while len(out) < limit and (part := r.read1(min(65_536, limit - len(out)))):
        out += part
        if time.monotonic() > end:
            raise TimeoutError
    return bytes(out)


Opener = Callable[[urllib.request.Request, float], Any]


def _open(req: urllib.request.Request, timeout: float) -> Any:
    headers = {**dict(req.header_items()), "Referer": ""}  # empty: none is sent
    return net.open_public(req.full_url, timeout=timeout, headers=headers, deadline=SECONDS)


def fetch(
    url: str, etag: str | None = None, modified: str | None = None, opener: Opener = _open
) -> Fetched:
    """A feed by conditional GET, through fieldkit's opener that connects to public addresses
    only. ``body`` None means the feed is unchanged since ``etag``/``modified``."""
    if not web_link(url):
        raise FeedError("not an http(s) address")
    headers = {
        "User-Agent": net.agent(),
        "Accept": "application/rss+xml, application/atom+xml, application/feed+json, "
        "application/xml;q=0.9, */*;q=0.5",
    }
    for name, value in (("If-None-Match", etag), ("If-Modified-Since", modified)):
        if value and value.isprintable():  # fieldkit sends no control character
            headers[name] = value
    req = urllib.request.Request(net.ascii_url(url), headers=headers)
    try:
        with opener(req, 30) as resp:
            body = body_of(resp, FEED_MAX + 1)
            got_etag, got_mod = resp.headers.get("ETag"), resp.headers.get("Last-Modified")
            final = web_link(resp.geturl(), for_base=True) if hasattr(resp, "geturl") else ""
    except urllib.error.HTTPError as e:
        with suppress(OSError):
            e.close()
        if e.code == 304:
            return Fetched(None, etag, modified)
        raise FeedError(f"HTTP {e.code}") from None
    except ValueError:  # fieldkit refuses an address that is not public
        raise FeedError("refused: not a public address") from None
    except (OSError, urllib.error.URLError) as e:
        raise FeedError(f"could not connect ({type(e).__name__})") from None
    if len(body) > FEED_MAX:
        raise FeedError("feed over the size limit")
    return Fetched(body, got_etag or etag, got_mod or modified, final or url)


IMAGE_MAX = 1000  # characters of a picture's address


class _Meta(HTMLParser):
    """The pictures a page names for itself, og:image before twitter:image."""

    def __init__(self) -> None:
        super().__init__()
        self.found: dict[str, list[str]] = {"og": [], "twitter": []}

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag != "meta":
            return
        a = dict(attrs)
        name = (a.get("property") or a.get("name") or "").lower()
        if name in ("og:image", "og:image:secure_url", "twitter:image"):
            self.found[name.split(":")[0]].append(a.get("content") or "")


def page_images(body: bytes) -> list[str]:
    """The absolute https pictures a page names for itself, in the order to try them."""
    # shortcut: a relative address is dropped, since the page's address after redirects is
    # not known here; resolve it once fieldkit's fetch returns the final address
    p = _Meta()
    p.feed(body[:200_000].decode("utf-8", "replace"))
    links = map(web_link, p.found["og"] + p.found["twitter"])
    return [u for u in links if u.startswith("https://") and len(u) <= IMAGE_MAX]


PICTURE_MAX = 5_000_000
PICTURE_TRIES = 3


def _picture(link: str, limit: int, timeout: int) -> bytes:
    with net.open_public(link, timeout=timeout, deadline=SECONDS) as r:
        return body_of(r, limit)


def picture(
    links: list[str], get: Any = _picture, *, prepare: Callable[[bytes], bytes] | None = None
) -> bytes:
    """The first picture that can be fetched and prepared, or b'' if none is usable.
    The mail carries the picture itself, so the reader's mail client never asks
    a publisher (or an address a publisher names) for anything."""
    for link in links[:PICTURE_TRIES]:
        try:
            raw = get(link, limit=PICTURE_MAX, timeout=15)
        except urllib.error.HTTPError as e:
            with suppress(OSError):
                e.close()
            continue
        except Exception:  # pylint: disable=broad-exception-caught
            continue  # a picture is optional: no failure of its server may cost the article
        if raw and prepare:
            raw = prepare(raw)
        if raw:
            return raw
    return b""


class Page(str):
    """An article's text for the model, with the article itself as blocks (``reader.py``) and
    the bytes of its picture beside it, fetched when first read."""

    pictures: tuple[str, ...] = ()
    blocks: Sequence[dict[str, Any]] = ()
    missing: str = ""  # why this is not the whole article, in this app's words; '' when it is
    url: str = ""  # the article a Reddit post only links to

    @classmethod
    def of(cls, text: str, **parts: Any) -> Page:
        made = cls(text)
        made.__dict__.update(parts)
        return made

    @functools.cached_property
    def image(self) -> bytes:
        return picture(list(self.pictures)) if self.pictures else b""
