"""Invented feeds and helpers. Every name, address and story here is made up; addresses use
the reserved ``.test`` and ``.example`` names."""

from __future__ import annotations

import io
import json
from email.message import Message
from types import SimpleNamespace
from typing import Any

from briefing import feeds, fetch
from briefing.feeds import Entry
from PIL import Image

RSS = b"""<?xml version="1.0"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>Example News</title>
<item><title>Widgetd 4.2 fixes a critical flaw &amp; more</title><link>https://news.example/widgetd</link>
<guid>tag:news.example,1</guid><description>&lt;p&gt;Widgetd &lt;b&gt;4.2&lt;/b&gt; is out.&lt;/p&gt;</description>
<pubDate>Wed, 09 Dec 2026 08:00:00 +0100</pubDate><dc:creator>A. Writer</dc:creator></item>
<item><title>Bad link item</title><link>javascript:alert(1)</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Example</title>
<entry><title>Cloud suite retires basic sign-in</title><id>urn:example:2</id>
<link rel="alternate" href="/posts/2"/><updated>2026-12-09T07:30:00Z</updated>
<summary>The old sign-in goes in March.</summary><author><name>B. Author</name></author></entry>
</feed>"""

RDF = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://rdf.example/"><title>RDF Example</title></channel>
<item rdf:about="https://rdf.example/3"><title>Retro console gets a new cart</title>
<link>https://rdf.example/3</link><description>A cartridge.</description><dc:date>2026-12-09T06:00:00Z</dc:date></item>
</rdf:RDF>"""

JSONFEED = json.dumps(
    {
        "version": "https://jsonfeed.org/version/1.1",
        "title": "JSON Example",
        "items": [
            {
                "id": "j1",
                "url": "https://json.example/1",
                "title": "Home hub adds a new card",
                "content_html": "<p>Hello <script>alert(1)</script>world</p>",
                "date_published": "2026-12-09T05:00:00+00:00",
                "authors": [{"name": "C. Poster"}],
            },
            {"id": "j2", "title": "No link at all"},
        ],
    }
).encode()


# An invented article on a page with everything a publisher puts round one
ARTICLE = b"""<!doctype html><html><head><meta charset="utf-8"><title>Widgetd 4.2 is out</title>
<style>p{color:red}</style></head><body>
<header><nav><ul><li><a href="/">Home</a></li><li><a href="/news">News</a></li></ul></nav></header>
<main><article><h1>Widgetd 4.2 fixes a critical flaw</h1><p class="byline">By A. Writer</p>
<figure><picture><source srcset="/img/rack-600.webp 600w, /img/rack-1200.webp 1200w">
<img src="/img/rack.jpg" alt="A rack of invented routers" width="1200" height="675"></picture>
<figcaption>The routers the flaw reaches.</figcaption></figure>
<p>Widgetd 4.2 was released on Tuesday and closes a flaw that let anyone on the same network
sign in without a password. The project says every version since 4.0 is affected &amp; that it
knows of attacks already under way.</p>
<h2>What to do</h2>
<ol><li>Update to 4.2.</li><li>Restart the service.<li>Change the <b>admin</b> password.</ol>
<pre><code>    sudo widgetd update
    sudo widgetd restart</code></pre>
<blockquote><p>We should have found this sooner.</p><p>We are sorry.</p></blockquote>
<h3>Affected versions</h3>
<table><tr><th>Version</th><th>Fixed in</th></tr><tr><td>4.0</td><td>4.2</td></tr>
<tr><td>4.1</td><td>4.2</td></tr></table>
<p>Version 3 is not affected, but its support ends in March and the project asks everyone who
still runs it to move before then. A tool that moves the settings across comes with 4.2.</p>
<div class="related-stories"><h3>Related</h3><ul><li><a href="/a">Another story</a></li></ul></div>
<aside class="newsletter"><p>Sign up for our newsletter to get this in your inbox.</p></aside>
</article></main><section id="comments"><p>First!</p></section>
<footer><p>Copyright Example News.</p></footer></body></html>"""


class Resp:
    """What urllib's opener returns, enough for feeds.fetch."""

    def __init__(self, body: bytes, headers: Any = None, url: str = "") -> None:
        self.body, self.headers, self.url = body, headers or {}, url

    def geturl(self) -> str:
        return self.url

    def read1(self, n: int = -1) -> bytes:
        part, self.body = self.body[:n], self.body[n:]
        return part

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class Slow(Resp):
    """A response whose body comes one byte a second, on a clock of its own: nothing waits."""

    def __init__(self, monkeypatch: Any, body: bytes) -> None:
        super().__init__(body, Message())
        self.now = 0.0
        monkeypatch.setattr(feeds, "time", SimpleNamespace(monotonic=lambda: self.now))

    def read1(self, n: int = -1) -> bytes:
        self.now += 1
        return super().read1(min(n, 1))


def page(body: bytes, headers: str = "text/html; charset=utf-8", url: str = "") -> Resp:
    """What ``net.open_public`` gives for a page."""
    sent = Message()
    sent["Content-Type"] = headers
    return Resp(body, sent, url)


def no_page(*_a, **_kw):
    """A page or a picture nobody answers for."""
    raise OSError("no network here")


def picture(size: tuple[int, int] = (640, 360)) -> bytes:
    """An invented picture with enough in it not to pass for a plain background."""
    out = io.BytesIO()
    Image.effect_noise(size, 60).convert("RGB").save(out, "PNG")
    return out.getvalue()


def entries(
    n: int, prefix: str = "Story", text: str = "Invented text.", dated: bool = True
) -> list[Entry]:
    """``n`` entries in feed order, all published now (so ties keep that order), or undated."""
    from fieldkit import runs

    now = runs.parse(runs.now())
    return [
        Entry(
            guid=f"{prefix}-{k}",
            url=f"https://news.example/{prefix.lower()}/{k}",
            title=f"{prefix} number {k}",
            text=text,
            published=now.strftime(runs.FORMAT) if dated else None,
        )
        for k in range(n)
    ]


def source(db, title="Example News", url="https://news.example/feed", section="other", kind="rss"):
    return db.run(
        "INSERT INTO sources (kind, title, url, section) VALUES (?, ?, ?, ?)",
        kind,
        title,
        url,
        section,
    )


def items(db, source_id, made: list[Entry]) -> list[int]:
    """Every item ID of the source, oldest first, so items stored earlier come before ``made``."""
    fetch.store(db, source_id, made)  # not a first read: no date window
    return [
        r["id"] for r in db.all("SELECT id FROM items WHERE source_id = ? ORDER BY id", source_id)
    ]


class Model:
    """A stand-in model answering each prompt with the next of ``answers`` (a string, or a
    function of the prompt). The question which stories report one event gets ``same`` and is
    not kept in ``prompts``."""

    def __init__(self, *answers, finish: str = "stop", same: str = '{"same": []}') -> None:
        self.same = same
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.budgets: list[int | None] = []  # max_tokens of each call
        self.finish = finish
        self.model, self.url = "test-model", "test"
        self.usage = SimpleNamespace(calls=0, cost=0.0)

    def complete_full(self, prompt, *_a, **_kw):
        from fieldkit.llm import Completion  # pylint: disable=import-outside-toplevel

        if prompt.startswith("TASK: find"):
            return Completion(self.same, self.finish)
        self.prompts.append(prompt)
        self.budgets.append(_a[1] if len(_a) > 1 else _kw.get("max_tokens"))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        text = answer(prompt) if callable(answer) else answer
        return Completion(text, self.finish)
