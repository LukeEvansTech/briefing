"""An article as plain blocks: a publisher's page, or a Reddit post, reduced to headings,
paragraphs, lists, quotes, code, tables and pictures.

The page is someone else's text. Only words and https picture addresses leave this module: no
markup, script, embed or link does, so nothing a page carries can reach a browser or the phone.

The shape is ``fieldkit.markdown.plain``'s, with two kinds added: ``quote`` (``text``) and
``image`` (``url``, ``alt``, ``caption``).
"""

from __future__ import annotations

import itertools
import json
import re
import textwrap
import time
import urllib.error
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Iterator

from fieldkit import markdown, net

from . import reddit
from .config import Settings
from .feeds import PAGE_MAX, FeedError, Page, page_images, squash, web_link

Block = dict[str, Any]
ARTICLE_MAX = 12_000  # characters of an article given to the model
ARTICLE_MIN = 400  # characters; less than this is a blocked or paywalled page
TEASER_MAX = 1200  # a page that says it is for subscribers and gives less than this is a teaser
TEXT_MAX = 200_000  # characters of one copy; far past any real article
BLOCKS_MAX = 1500
IMAGES_MAX = 20
DEPTH_MAX = 100  # elements inside elements; only a hostile page goes deeper
ENDS = (".", "!", "?", ":", "…")
CUT = "The rest of this article is on the publisher's page."

SHORT = "the page gave too little text, as a subscriber-only or blocked page does"
SUBSCRIBERS = "it is for subscribers only"
NO_PAGE = "it is a file, not a web page"
SCRIPTED = "its page only works in a browser"

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
VOID |= {"track", "wbr"}
DROP = {"script", "style", "noscript", "template", "nav", "header", "footer", "aside", "svg"}
DROP |= {"iframe", "object", "embed", "video", "audio", "canvas", "button", "select", "textarea"}
DROP |= {"head", "dialog", "menu", "math"}
INLINE = {"a", "abbr", "b", "bdi", "bdo", "big", "cite", "code", "data", "del", "dfn", "em"}
INLINE |= {"font", "i", "ins", "kbd", "label", "mark", "q", "s", "samp", "small", "span"}
INLINE |= {"strike", "strong", "sub", "sup", "time", "tt", "u", "var"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
# what surrounds an article, by the names sites give it
JUNK = re.compile(
    r"(?:^|[_-])(?:related|recommend\w*|sidebar|shar(?:e|ing)|social|newsletter"
    r"|subscri\w+|sign-?up|promo\w*|sponsor\w*|advert\w*|ads?|cookies?|consent|breadcrumbs?|byline"
    r"|author-?(?:bio|box|info)|tags?|toc|pagination|footer|nav(?:bar|igation)?|menu|popup|modal"
    r"|outbrain|taboola|hidden|sr-only|visually-hidden|screen-reader\w*)(?:$|[_-])",
    re.I,
)
REPLIES = re.compile(r"^(?:comments?|disqus|respond)(?:$|[_-])", re.I)
UNSEEN = re.compile(r"\b(?:sr-only|visually-hidden|screen-reader-text)\b", re.I)
# a line of a page's own furniture inside its article
FURNITURE = re.compile(
    r"(?:by|filter|share|follow|most popular|latest (?:articles|posts|news)|read more|related"
    r"|advertisement|sponsored|featured resources"
    r"|related (?:articles|posts|stories)|share this(?: article| post)?)\W*"
    r"|(?:found this article interesting|follow (?:us|topics) |subscribe to |sign up (?:for|to) "
    r"|(?:image|photo|picture)(?: credit)?: |read more: |also read: |see also: ).{0,300}",
    re.I,
)
# the part of a picture's address that names a size, not a picture
SIZED = re.compile(
    r"(?<=[?&])(?:w|h|q|width|height|quality|resize|fit|dpr|ssl|format|auto)=[^&]*&?"
)
# what a heading's own link adds to its words
LINK_MARK = re.compile(r"\s*(?:copy link(?: to \w+)?|permalink|[#¶§])$", re.I)
# pages whose entry is drawn by a script in the browser: what they send is about something else
DRAWN = re.compile(r"https://www\.microsoft\.com/[^?#]*/roadmap\b", re.I)


class _Node:
    __slots__ = ("tag", "attrs", "kids", "up", "size")

    def __init__(self, tag: str, attrs: dict[str, str], up: _Node | None) -> None:
        self.tag, self.attrs, self.up = tag, attrs, up
        self.kids: list[_Node | str] = []
        self.size = 0  # characters of text inside

    def find(self, *tags: str) -> Iterator[_Node]:
        for kid in self.kids:
            if isinstance(kid, _Node):
                if kid.tag in tags:
                    yield kid
                yield from kid.find(*tags)

    def top(self, *tags: str) -> Iterator[_Node]:
        """As ``find``, but none that sits inside another, or inside what is never shown."""
        for kid in self.kids:
            if isinstance(kid, _Node):
                if kid.tag in tags:
                    yield kid
                elif kid.tag not in DROP:
                    yield from kid.top(*tags)


class _Tree(HTMLParser):
    """The page as nodes, with the end tags HTML lets a page leave out."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = self.at = _Node("root", {}, None)
        self.depth = 0

    def _close(self, tags: set[str], stop: set[str]) -> None:
        """End the nearest open element of ``tags``, unless one of ``stop`` is met first."""
        node: _Node | None = self.at
        depth = self.depth
        while node is not None and node.up is not None and node.tag not in stop:
            if node.tag in tags:
                self.at, self.depth = node.up, depth - 1
                return
            node, depth = node.up, depth - 1

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag not in INLINE and tag not in VOID:
            self._close({"p"}, {"div", "li", "td", "th", "blockquote", "section", "article"})
        if tag == "li":
            self._close({"li"}, {"ul", "ol"})
        elif tag in ("td", "th"):
            self._close({"td", "th"}, {"tr", "table"})
        elif tag == "tr":
            self._close({"tr"}, {"table"})
        elif tag in ("dt", "dd"):
            self._close({"dt", "dd"}, {"dl"})
        node = _Node(tag, {k: v or "" for k, v in attrs}, self.at)
        self.at.kids.append(node)
        if tag not in VOID and self.depth < DEPTH_MAX:
            self.at, self.depth = node, self.depth + 1

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID and tag not in INLINE:
            return  # HTML ignores the slash on these: <div/> is an open <div>
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        self._close({tag}, set())

    def handle_data(self, data: str) -> None:
        self.at.kids.append(data)
        n = len(data.strip()) if self.at.tag not in ("script", "style") else 0
        node: _Node | None = self.at
        while n and node is not None:
            node.size += n
            node = node.up


def _junk(node: _Node, whole: int) -> bool:
    if node.tag in DROP or "hidden" in node.attrs:
        return True
    if "display:none" in node.attrs.get("style", "").replace(" ", "").lower():
        return True
    if node.tag in ("article", "main", "body", "html"):
        return False
    if node.tag in INLINE:  # a word of a sentence, unless only a screen reader is told it
        return bool(UNSEEN.search(node.attrs.get("class", "")))
    # a utility class such as "toc-visible:mt-4" names a state, not the element
    names = f"{node.attrs.get('class', '')} {node.attrs.get('id', '')}".split()
    if any(REPLIES.search(n) for n in names):
        return True
    # a name is a hint: what holds a third of the page's words is the article, not beside it
    return node.size * 3 < whole and any(JUNK.search(n) for n in names if ":" not in n)


def _words(node: _Node, skip: set[str], raw: bool = False) -> str:
    """The text of a node without what ``skip`` names. ``raw`` keeps its line breaks."""
    out = []
    for kid in node.kids:
        if isinstance(kid, str):
            out.append(kid)
        elif kid.tag == "br":
            out.append("\n")
        elif kid.tag not in skip and kid.tag not in ("script", "style", "template"):
            inner = _words(kid, skip, raw)
            block = kid.tag not in INLINE and kid.tag not in VOID
            out.append(
                inner + ("\n" if raw and not inner.endswith("\n") else " ") if block else inner
            )
    return "".join(out)


def _linked(node: _Node) -> int:
    return sum(a.size for a in node.find("a"))


def _number(text: str) -> int:
    found = re.match(r"\s*(\d{1,5})", text)
    return int(found[1]) if found else 0


def _srcset(text: str) -> str:
    """The address in a ``srcset`` nearest above the width a phone or a page shows."""
    sized = []
    for part in re.split(r",\s+|(?<=\d[wx]),", text[:20_000]):
        address, *size = part.strip(", \n\t").split()[:2] or [""]
        wide = _number(size[0]) if size else 1
        if address:
            sized.append((wide * (600 if not size or size[0].endswith("x") else 1), address))
    wanted = [s for s in sized if s[0] >= 1000]
    return min(wanted)[1] if wanted else max(sized)[1] if sized else ""


def _site(url: str) -> str:
    return ".".join((urllib.parse.urlsplit(url).hostname or "").split(".")[-2:])


def _image(node: _Node, base: str) -> str:
    """The https address of an ``img`` or ``picture``, or '' for none, an icon, a tracker, or an
    advertisement or badge (a picture that links to another site than its own and the page's)."""
    img = node if node.tag == "img" else next(node.find("img"), node)
    a = img.attrs
    if any(0 < _number(a.get(side, "")) < 80 for side in ("width", "height")):
        return ""
    sets = [a.get("data-srcset", ""), a.get("srcset", "")]
    if node.tag == "picture":
        sets += [
            s.attrs.get("data-srcset") or s.attrs.get("srcset", "") for s in node.find("source")
        ]
    given = [a.get(k, "") for k in ("data-src", "data-lazy-src", "data-original", "src")]
    for found in [_srcset(s) for s in sets if s] + given:
        url = web_link(found, base) if found and not found.startswith("data:") else ""
        if url.startswith("http://"):  # most sites answer https for an old http address
            url = "https://" + url[7:]
        if url and len(url) <= 2000 and not url.split("?")[0].lower().endswith((".svg", ".ico")):
            link = next((n for n in _chain(node) if n.tag == "a"), None)
            to = web_link(link.attrs.get("href", ""), base) if link else ""
            return "" if to and _site(to) not in (_site(base), _site(url)) else url
    return ""


class _Blocks:
    """Walks the tree once: each block with the node it sits in and how many of its characters
    are words of the page's own, not links."""

    def __init__(self, base: str, whole: int) -> None:
        self.base, self.whole = base, whole
        self.out: list[tuple[Block, _Node, int]] = []
        self.run: list[tuple[str, bool]] = []
        self.seen: set[str] = set()

    def add(self, block: Block, owner: _Node, weight: int = 0) -> None:
        self.out.append((block, owner, weight))

    def flush(self, owner: _Node) -> None:
        text = squash("".join(t for t, _ in self.run))
        linked = len(squash("".join(t for t, link in self.run if link)))
        self.run = []
        if text and linked < 0.9 * len(text):
            self.add({"type": "paragraph", "text": text}, owner, len(text) - linked)

    def image(self, node: _Node, owner: _Node, caption: str = "") -> bool:
        url = _image(node, self.base)
        if not url:
            return False
        key = SIZED.sub("", url)
        if key in self.seen:
            return True
        self.seen.add(key)
        img = node if node.tag == "img" else next(node.find("img"), node)
        alt = squash(img.attrs.get("alt", ""))[:300]
        self.add({"type": "image", "url": url, "alt": alt, "caption": caption[:500]}, owner)
        return True

    def figure(self, node: _Node) -> bool:
        pictures = list(node.find("picture"))
        inside = {id(i) for p in pictures for i in p.find("img")}
        pictures += [i for i in node.find("img") if id(i) not in inside]
        if not pictures or any(node.find("pre", "table")):
            return False
        captions = " ".join(squash(_words(c, DROP)) for c in node.top("figcaption"))
        for n, picture in enumerate(pictures):
            self.image(picture, node, captions if n == len(pictures) - 1 else "")
        return True

    def listed(self, node: _Node) -> None:
        if node.size and _linked(node) > 0.7 * node.size:
            return  # a menu, tags or related links
        ordered = node.tag == "ol"
        number = _number(node.attrs.get("start", "")) or 1
        items: list[str] = []
        first = number

        def end() -> None:
            if items:
                block: Block = {"type": "list", "ordered": ordered, "items": list(items)}
                if ordered and first != 1:
                    block["start"] = first
                self.add(block, node, sum(map(len, items)))
                items.clear()

        apart = {"ul", "ol", "pre", "table", "figure", "img", "picture"}
        for li in (k for k in node.kids if isinstance(k, _Node) and not _junk(k, self.whole)):
            text = squash(_words(li, DROP | apart))
            if text:
                items.append(text)
                number += 1
            for kid in li.top(*apart):
                if kid.tag in ("ul", "ol") and not any(kid.find("pre", "table", "img")):
                    items += [
                        t for t in (squash(_words(n, DROP | apart)) for n in kid.find("li")) if t
                    ]
                    continue
                end()
                self.one(kid, node, False)
                first = number
        end()

    def table(self, node: _Node) -> bool:
        if any(node.find("table", "pre", "p", "h2", "h3")):
            return False  # laid out with a table, not a table
        rows = []
        for tr in node.find("tr"):
            cells = [k for k in tr.kids if isinstance(k, _Node) and k.tag in ("td", "th")]
            rows.append([squash(_words(c, DROP)) for c in cells][:12])
        rows = [r for r in rows[:200] if any(r)]
        wide = max(map(len, rows), default=0)
        if len(rows) < 2 or wide < 2:
            return False
        rows = [r + [""] * (wide - len(r)) for r in rows]
        block = {"type": "table", "header": rows[0], "rows": rows[1:]}
        self.add(block, node, sum(len(c) for r in rows for c in r))
        return True

    def one(self, kid: _Node, owner: _Node, link: bool) -> None:
        tag = kid.tag
        if _junk(kid, self.whole):
            return
        if tag == "br":
            if self.run and self.run[-1][0] == "\n":
                self.flush(owner)
            else:
                self.run.append(("\n", link))
        elif tag in ("img", "picture"):
            if _image(kid, self.base):
                self.flush(owner)
                self.image(kid, owner)
        elif tag in INLINE:
            self.walk(kid, link or tag == "a", owner)
        else:
            self.flush(owner)
            if tag in HEADINGS:
                text = LINK_MARK.sub("", squash(_words(kid, DROP)))
                if text:
                    self.add({"type": "heading", "level": int(tag[1]), "text": text[:300]}, owner)
                for img in kid.find("img"):
                    self.image(img, owner)
            elif tag == "pre":
                code = textwrap.dedent(_words(kid, set(), raw=True).strip("\n")).rstrip()
                if code:
                    self.add({"type": "code", "text": code}, owner, len(code))
            elif tag == "blockquote":
                self.quote(kid, owner)
            elif tag in ("ul", "ol"):
                self.listed(kid)
            elif (tag == "figure" and self.figure(kid)) or (tag == "table" and self.table(kid)):
                pass
            else:
                self.walk(kid, link, kid)
                self.flush(kid)

    def quote(self, node: _Node, owner: _Node) -> None:
        """A quote's paragraphs as one block, then the pictures and code it held."""
        outer, self.out = self.out, []
        self.walk(node, False, node)
        self.flush(node)
        inner, self.out = self.out, outer
        said = [b["text"] for b, _, _ in inner if b["type"] in ("paragraph", "heading", "quote")]
        said += [i for b, _, _ in inner if b["type"] == "list" for i in b["items"]]
        if said:
            text = "\n\n".join(said)
            self.add({"type": "quote", "text": text}, owner, len(text))
        for block, _, weight in inner:
            if block["type"] in ("image", "code", "table"):
                self.add(block, owner, weight)

    def walk(self, node: _Node, link: bool, owner: _Node) -> None:
        for kid in node.kids:
            if isinstance(kid, str):
                self.run.append((kid, link))
            else:
                self.one(kid, owner, link)


def _chain(node: _Node | None) -> Iterator[_Node]:
    while node is not None:
        yield node
        node = node.up


def _body(tree: _Node, found: list[tuple[Block, _Node, int]]) -> _Node:
    """The element that holds the article: the ``article`` or ``main`` with at least half of the
    page's own words, else the smallest element that still holds nearly all of them."""
    held: dict[int, int] = {}
    nodes: dict[int, _Node] = {}
    for _, owner, weight in found:
        for up in _chain(owner):
            held[id(up)] = held.get(id(up), 0) + weight
            nodes[id(up)] = up
    total = held.get(id(tree), 0)
    for tag in ("article", "main"):
        named = [
            n
            for n in nodes.values()
            if n.tag == tag or (tag == "main" and n.attrs.get("role") == tag)
        ]
        best = max(named, key=lambda n: held[id(n)], default=None)
        if best is not None and held[id(best)] * 2 >= total:
            return best
    at = tree
    while True:
        kids = [k for k in at.kids if isinstance(k, _Node) and id(k) in held and k.tag != "p"]
        best = max(kids, key=lambda n: held[id(n)], default=None)
        if (
            best is None
            or held[id(best)] < 0.85 * held[id(at)]
            or best.tag in ("ul", "ol", "table")
        ):
            return at
        at = best


def untitled(blocks: Iterable[Block], title: str) -> list[Block]:
    """The blocks without a heading that only says the title again."""
    same = re.sub(r"\W+", "", title).lower()
    return [
        b for b in blocks if b["type"] != "heading" or re.sub(r"\W+", "", b["text"]).lower() != same
    ]


def _tidy(blocks: list[Block]) -> list[Block]:
    """Without a byline or a date above the first sentence, a line said
    before, the page's own furniture, and a heading that nothing follows."""
    out: list[Block] = []
    kept: list[Block] = []
    said: set[str] = set()
    begun = False
    for b in blocks:
        text = b.get("text") or (" ".join(b["items"]) if b["type"] == "list" else "")
        if b["type"] in ("heading", "paragraph", "list"):
            if FURNITURE.fullmatch(text) or (b["type"] != "list" and text in said):
                continue
            said.add(text)
            if not begun and b["type"] == "heading" and b["level"] == 1:
                continue  # the title, which the page already shows
            said_so = b["items"] if b["type"] == "list" else [text]
            begun = begun or any(len(t) >= 60 or t.rstrip("\"'”’)").endswith(ENDS) for t in said_so)
            if not begun and (b["type"] != "heading" or b["level"] > 3):
                continue
        begun = begun or b["type"] in ("code", "quote", "table")
        kept.append(b)
    for b in reversed(kept):
        if b["type"] == "heading":
            if not out or (out[-1]["type"] == "heading" and out[-1]["level"] <= b["level"]):
                continue
        out.append(b)
    out.reverse()
    return out


def _capped(blocks: list[Block]) -> list[Block]:
    out: list[Block] = []
    size = images = 0
    for b in blocks:
        size += len(json.dumps(b, ensure_ascii=False))
        images += b["type"] == "image"
        if len(out) >= BLOCKS_MAX or size > TEXT_MAX:
            if not out and b.get("text"):  # one block as long as a book
                out.append({**b, "text": b["text"][:TEXT_MAX]})
            return [*out, {"type": "paragraph", "text": CUT}]
        if b["type"] != "image" or images <= IMAGES_MAX:
            out.append(b)
    return out


def text_of(blocks: list[Block]) -> str:
    """The words of the blocks, for the model."""
    out = []
    for b in blocks:
        if b["type"] == "list":
            out.append("\n".join(f"- {i}" for i in b["items"]))
        elif b["type"] == "table":
            out.append("\n".join(" | ".join(r) for r in [b["header"], *b["rows"]]))
        elif b["type"] != "image":
            out.append(b["text"])
    return "\n\n".join(out)


def blocks_of(html: str, base: str = "") -> list[Block]:
    """The article in a page, as blocks."""
    tree = _Tree()
    tree.feed(html)
    tree.close()
    walk = _Blocks(base, tree.root.size)
    walk.walk(tree.root, False, tree.root)
    walk.flush(tree.root)
    body = _body(tree.root, walk.out)
    inside = [b for b, owner, _ in walk.out if any(up is body for up in _chain(owner))]
    return _capped(_tidy(inside))


FREE = re.compile(r'"isAccessibleForFree"\s*:\s*"?(true|false)', re.I)
CHARSET = re.compile(rb"<meta[^>]{0,200}charset=[\"']?\s*([\w-]{2,30})", re.I)


# the text encodings of web pages, and the wider one browsers read each narrow name as
CODEC = re.compile(
    r"utf-?(?:8|16)|iso-?(?:8859|2022)|windows-|cp\d|x?-?sjis|shift|euc|gb|big5|koi8", re.I
)
WIDER = {"iso-8859-1": "cp1252", "latin-1": "cp1252", "latin1": "cp1252", "us-ascii": "cp1252"}
WIDER |= {"ascii": "cp1252", "gb2312": "gb18030", "gbk": "gb18030"}


def decoded(body: bytes, charset: str | None) -> str:
    found = CHARSET.search(body[:4096])
    for name in (charset, found[1].decode("ascii") if found else None):
        name = WIDER.get((name or "").lower(), name)
        try:
            if name and CODEC.match(name):
                # half of an emoji is no text: it could be neither stored nor sent
                return body.decode(name, "replace").encode("utf-8", "replace").decode()
        except (LookupError, ValueError):
            continue
    return body.decode("utf-8", "replace")


def page(body: bytes, base: str = "", charset: str | None = None) -> Page:
    """A fetched page as an article. ``missing`` says why when it does not hold one."""
    html = decoded(body, charset)
    blocks = blocks_of(html, base)
    text = text_of(blocks)
    pictures = tuple(page_images(body))
    if pictures and not any(b["type"] == "image" for b in blocks):
        blocks.insert(0, {"type": "image", "url": pictures[0], "alt": "", "caption": ""})
    free = FREE.search(html)
    missing = ""
    if DRAWN.match(base):
        missing = SCRIPTED
    elif len(text) < ARTICLE_MIN:
        missing = SHORT
    elif free and free[1].lower() == "false" and len(text) < TEASER_MAX:
        missing = SUBSCRIBERS
    return Page.of(text[:ARTICLE_MAX], blocks=blocks, pictures=pictures, missing=missing)


Opener = Callable[..., Any]
PAGES = ("text/html", "application/xhtml+xml", "text/plain")
SECONDS = 60  # a whole download: a timeout alone starts again with every byte that comes


def body_of(r: Any, limit: int, seconds: float = SECONDS) -> bytes:
    """Up to ``limit`` bytes of an open response, or TimeoutError when it takes too long."""
    out, end = bytearray(), time.monotonic() + seconds
    while len(out) < limit and (part := r.read1(min(65_536, limit - len(out)))):
        out += part
        if time.monotonic() > end:
            raise TimeoutError
    return bytes(out)


def read_page(url: str, opener: Opener | None = None) -> Page:
    """An article, through fieldkit's public-address fetch; raises FeedError for a refused or
    blocked page."""
    if not web_link(url):
        raise FeedError("not an http(s) address")
    try:
        with (opener or net.open_public)(url, timeout=30) as r:
            if r.headers.get("Content-Type") and r.headers.get_content_type() not in PAGES:
                raise FeedError(NO_PAGE)
            body, final = body_of(r, PAGE_MAX), web_link(r.geturl())
            charset = r.headers.get_content_charset()
    except urllib.error.HTTPError as e:
        raise FeedError(f"HTTP {e.code}") from None
    except ValueError:
        raise FeedError("refused: not a public address") from None
    except (OSError, urllib.error.URLError) as e:
        raise FeedError(f"could not connect ({type(e).__name__})") from None
    if body.startswith(b"%PDF") or (
        b"\0" in body[:1024] and body[:2] not in (b"\xff\xfe", b"\xfe\xff")
    ):
        raise FeedError(NO_PAGE)
    return page(body, final or url, charset)


# --- Reddit: the article is the post ---------------------------------------------------------

POST = re.compile(r"https://www\.reddit\.com/r/[^/]+/comments/([a-z0-9]{1,12})(?:/|$)")
# a link in a post's Markdown, kept as its words: the copy holds no link of the post's own
LINK = re.compile(r"!?\[([^\]\n]{1,500})\]\((?:https?://|/|#)[^)\s]{0,2000}(?:\s+\"[^\"\n]*\")?\)")
PICTURE_LINE = re.compile(r"\s*https://(?:preview|i)\.redd\.it/\S+\s*")
ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>~|^])")


def _plain(text: str) -> str:
    return ESCAPED.sub(r"\1", text).replace("&#x200B;", "").strip()


def markdown_blocks(text: str) -> list[Block]:
    """A post's Markdown as blocks, quotes included."""
    out: list[Block] = []
    lines = [ln for ln in text.replace("\r", "").split("\n") if not PICTURE_LINE.fullmatch(ln)]
    fenced, marked = False, []
    for ln in lines:
        fence = bool(re.match(r" {0,3}(?:```|~~~)", ln))
        marked.append((not fenced and ln.startswith(">") and ln[1:2] != "!", ln))
        fenced ^= fence
    for quoted, group in itertools.groupby(marked, lambda m: m[0]):
        part = [ln for _, ln in group]
        body = "\n".join(ln.lstrip("> ") if quoted else ln for ln in part)
        found = markdown.plain(markdown.blocks(LINK.sub(r"\1", body)))
        for b in found:
            if b["type"] == "list":
                b["items"] = [_plain(i) for i in b["items"]]
            elif b["type"] == "table":
                b["header"] = [_plain(c) for c in b["header"]]
                b["rows"] = [[_plain(c) for c in r] for r in b["rows"]]
            elif b["type"] != "code":
                b["text"] = _plain(b["text"])
        if quoted and found:
            found = [{"type": "quote", "text": text_of(found)}]
        out += [b for b in found if b.get("text", True)]
    return out


def read_post(client: reddit.Reddit | None, name: str, web: Callable[[str], Page]) -> Page:
    """A Reddit post: its own text and pictures. A post that is only a link has nothing of its
    own to read, so the page it links to is read instead."""
    if client is None:
        raise FeedError("Reddit credentials are not set")
    post = client.post(name)
    if not post.text and post.link:
        page = web(post.link)
        page.url = post.link
        return page
    blocks = _capped(
        markdown_blocks(post.text)
        + [{"type": "image", "url": u, "alt": "", "caption": ""} for u in post.pictures]
    )
    text = text_of(blocks)
    missing = "" if blocks else "the post has no text or picture of its own"
    return Page.of(text[:ARTICLE_MAX], blocks=blocks, pictures=post.pictures[:1], missing=missing)


def reader(s: Settings) -> Callable[[str], Page]:
    """What reads one story's article by its address."""
    client = reddit.Reddit(s.reddit_id, s.reddit_secret, s.reddit_refresh) if s.reddit_on else None

    def read(url: str) -> Page:
        post = POST.match(url)
        return read_post(client, f"t3_{post[1]}", read_page) if post else read_page(url)

    return read
