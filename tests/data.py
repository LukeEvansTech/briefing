"""Invented feeds and helpers. Every name, address and story here is made up; addresses use
the reserved ``.test`` and ``.example`` names."""

from __future__ import annotations

import json
from types import SimpleNamespace

from briefing import fetch
from briefing.feeds import Entry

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


class Resp:
    """What urllib's opener returns, enough for feeds.fetch."""

    def __init__(self, body: bytes, headers: dict | None = None) -> None:
        self.body, self.headers = body, headers or {}

    def read(self, _n: int = -1) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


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
