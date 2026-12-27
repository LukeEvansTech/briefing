"""Text that holds half of a character pair, as a JSON escape can: it is cleaned where it comes in,
so it can be stored, searched and sent."""

import json

import pytest
from briefing import copies, edition, feeds, fetch, letter, models

from . import data
from .test_edition import ranker, sorted_items
from .test_feed_limits import FEED, SITE, feed
from .test_feeds import rss


def answer(prompt):
    """A model whose every sentence holds half of a pair."""
    if prompt.startswith("TASK: rank"):
        return ranker(prompt).replace("Reason", r"Reason \ud83d")
    return json.dumps(
        {
            "summary": "It shipped \ud83d today.",
            "points": ["It is \ud83d out."],
            "matters": "It changes \ud83d much.",
            "know": "It ends \ud83d in March.",
        }
    )


def test_a_sentence_keeps_whole_pairs_and_replaces_half_of_one():
    assert models.sentence("Half \ud83d of a pair.", 100) == "Half ? of a pair."
    assert models.sentence("The other \ude00 half.", 100) == "The other ? half."
    assert models.sentence("A whole \U0001f600 pair.", 100) == "A whole \U0001f600 pair."


def test_an_edition_is_built_from_an_answer_with_half_a_pair(made):
    client, db, s = made
    ids = sorted_items(db, 3)
    model = data.Model(answer)

    def build(**kw):
        return edition.run(db, s, mail=False, model=model, read=lambda _u: "word " * 200, **kw)[1]

    def check():
        rows = db.all("SELECT id, why, summary, summary_from FROM items ORDER BY id")
        assert [tuple(r) for r in rows] == [
            (i, f"Reason ? {i}.", "It shipped ? today.", "article") for i in ids
        ]

    assert build() == "built"
    check()
    # the answers are kept as the model wrote them, and a rebuild reads those
    kept = db.one("SELECT COUNT(*) AS n FROM llm_cache WHERE answer LIKE ?", r"%\ud83d%")
    assert kept["n"] == 4
    calls = len(model.prompts)
    day = db.one("SELECT day FROM days")["day"]
    assert build(day=day, rebuild=True) == "built" and len(model.prompts) == calls
    check()

    # what is stored can be sent: the article, the mail and the phone's answers
    article = copies.view(db, None, ids[0])
    assert article is not None and article["summary"] == {
        "points": ["It is ? out."],
        "matters": "It changes ? much.",
        "know": "It ends ? in March.",
    }
    _subject, html, text = letter.render(s, letter.content(db, day))
    assert "It shipped ? today." in html and "It shipped ? today." in text
    assert (html + text).encode("utf-8")
    lead = client.get("/api/v1/today").json()["groups"][0]["items"][0]
    assert (lead["line"], lead["why"]) == ("It shipped ? today.", f"Reason ? {ids[0]}.")
    found = client.get("/api/v1/search", params={"q": "story"}).json()["items"]
    assert {i["line"] for i in found} == {"It shipped ? today."}


@pytest.mark.parametrize("raw", [False, True])
def test_a_json_feed_entry_with_half_a_pair_is_stored_with_the_rest(settings, db, raw):
    s = settings()
    sid = data.source(db, url="https://json.example/feed")
    titles = ["Before", "Half \ud83d of a pair", "A whole \U0001f600 pair"]
    body = json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "items": [
                {
                    "id": f"{n} {title}",
                    "url": f"https://json.example/{n}",
                    "title": title,
                    "content_text": f"Text: {title}.",
                    "authors": [{"name": f"Author of {title}"}],
                }
                for n, title in enumerate(titles)
            ],
        }
    ).encode()
    if raw:  # the half as bytes, not as an escape: Python's JSON reader takes that too
        body = body.replace(rb"Half \ud83d", b"Half \xed\xa0\xbd")
    fetch.run(db, s, reader=fetch.Reader(s, opener=lambda _r, _t: data.Resp(body)))
    rows = db.all("SELECT guid, title, text, author FROM items ORDER BY id")
    assert [tuple(r) for r in rows] == [
        (f"{n} {title}", title, f"Text: {title}.", f"Author of {title}")
        for n, title in enumerate(["Before", "Half ? of a pair", "A whole \U0001f600 pair"])
    ]
    assert db.one("SELECT last_error FROM sources WHERE id = ?", sid)["last_error"] is None
    assert db.one("SELECT status FROM fetch_runs")["status"] == "success"


def test_a_json_feed_decodes_unused_metadata_only_once(monkeypatch):
    item = {"url": "/story\ud83dq", "_extra": [[n, [n]] for n in range(500)]}
    data_in = json.loads(feed("json", []))
    data_in["items"].append(item)
    body = json.dumps(data_in).encode()
    loads = json.loads
    reads = []

    def read(raw):
        reads.append(len(raw))
        return loads(raw)

    monkeypatch.setattr(json, "loads", read)
    (entry,) = feeds.parse(body, FEED)
    assert entry.url == SITE + "story?q"
    assert reads == [len(body)]


def test_an_rss_entry_never_gives_half_a_pair():
    body = rss("Half &#xD83D; of a pair", "<p>Half &#55357; of a pair</p>")
    (e,) = feeds.parse(body, "https://r.example/feed")
    assert e.title == e.text == "Half \ufffd of a pair"
