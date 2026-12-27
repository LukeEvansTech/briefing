"""The line under a story: its summary, or the words of its feed when it has none."""

import json

from briefing import edition, feeds, letter

from . import data
from .test_edition import ranker, sorted_items


def test_a_line_that_is_only_an_address_is_left_out():
    assert letter.first_sentence("https://i.example/abc.jpeg") == ""
    assert letter.first_sentence("See https://i.example/abc.jpeg for it.").startswith("See")
    # a stored summary that fell back to the post's text is checked the same way
    assert letter.says("https://i.example/abc.jpeg") == "" and letter.says("It shipped.")


def test_what_a_feed_adds_is_never_shown_as_a_sentence():
    path = "/r/Invented/comments/1abc2de/two_reminders_this_week/"
    counts = (
        "Article URL: https://a.example/x Comments URL: https://b.example/item?id=1"
        " Points: 307 # Comments: 89"
    )
    for raw in (path, counts, "The post Widgetd 4 appeared first on Invented Blog .", "", None):
        assert letter.first_sentence(raw) == "" and edition.trimmed(raw) == ""
    assert letter.first_sentence(f"My tool reads feeds. It is free. {counts}") == (
        "My tool reads feeds."
    )
    post = "The post explains the fix. The post Widgetd 4 appeared first on Invented Blog ."
    assert letter.first_sentence(post) == "The post explains the fix."
    cut = "It is about the […] The post Widgetd in the U.S. market appeared first on Blog ."
    assert letter.first_sentence(cut) == edition.trimmed(cut) == ""
    said = "The post about it appeared first on Friday."  # a summary's words, not a feed's
    assert letter.says(said) == said
    said += " It was removed later."
    assert letter.first_sentence(said) == "The post about it appeared first on Friday."
    assert letter.first_sentence("Points: we scored 3.") == "Points: we scored 3."


def test_a_pick_takes_the_tag_of_its_urgent_report():
    base = {"story": "s", "customer": None, "urgent": 0, "alerted": None, "pick": 0, "fetched": ""}
    pick = {**base, "id": 1, "kit": None, "pick": 1, "published": "2026-12-01"}
    new = {**base, "id": 2, "kit": "Other 2", "published": "2026-12-03"}
    old = {**base, "id": 3, "kit": "Widgetd 4", "urgent": 1, "published": "2026-12-02"}
    _, kit = letter.beside(None, [pick], [pick, new, old], set())
    assert [(i["id"], i["kit"], i["urgent"]) for i in kit] == [(1, "Widgetd 4", 1)]


def test_a_sentence_is_not_cut_at_an_abbreviation():
    first = (
        "In early December, Amazon, along with others, joined in support of the U.S."
        " government\u2019s guidance to adopt it."
    )
    assert letter.first_sentence(first + " Advances in research followed.") == first
    assert letter.first_sentence("Use a proxy, e.g. Widgetd vs. Other. Next.") == (
        "Use a proxy, e.g. Widgetd vs. Other."
    )
    assert letter.first_sentence("Widgetd 4 is out") == "Widgetd 4 is out"  # whole, not cut
    for cut in ("They joined the U.S. " + "and more " * 40 + "ended.", "It is about the new […]"):
        assert letter.first_sentence(cut) == ""
    assert letter.first_sentence("Only the first few words… Read more.") == ""
    assert letter.first_sentence("The fix covers version 11. More here […]") == (
        "The fix covers version 11."
    )
    assert letter.first_sentence("It has USB-C. More here […]") == "It has USB-C."
    assert letter.first_sentence("1. Install it. 2. Run it.") == "1. Install it."


def test_a_failed_summary_is_asked_again_then_trimmed_feed_text():
    long = "First sentence here. " * 30
    assert edition.trimmed(long).endswith("here.") and len(edition.trimmed(long)) <= 400
    assert edition.trimmed("one two " * 100) == ""  # no sentence ends in time
    assert edition.trimmed("It shipped. The rest is cut off here […]") == "It shipped."
    assert edition.trimmed("") == ""
    quoted = "He said \u201cgo.\u201d " + "x" * 450
    assert edition.trimmed(quoted) == "He said \u201cgo.\u201d"


def test_a_customer_or_kit_story_that_is_no_pick_is_summarised_too(settings, db, monkeypatch):
    s = settings(BRIEFING_PICKS="1")
    monkeypatch.setattr(letter, "CUSTOMERS_MAX", 1)
    ids = sorted_items(db, 5)
    db.run("UPDATE items SET customer = 'Cloud Suite', published = '2026-12-01 00:00:00'")
    db.run("UPDATE items SET customer = NULL WHERE id IN (?, ?)", ids[0], ids[3])
    db.run("UPDATE items SET published = '2026-12-02 00:00:00' WHERE id = ?", ids[2])
    db.run("UPDATE items SET kit = 'Widgetd 4', urgent = 1 WHERE id = ?", ids[3])
    model = data.Model(
        lambda p: ranker(p) if p.startswith("TASK: rank") else json.dumps({"summary": "Said."})
    )
    asked = []
    monkeypatch.setattr(feeds, "picture", lambda links, **_kw: asked.append(links) or b"")

    def read(url):
        page = feeds.Page("Long enough to count as an article. " * 20)
        page.pictures = (url,)
        return page

    edition.run(db, s, mail=False, model=model, read=read)
    page = letter.content(db, db.one("SELECT day FROM days")["day"])
    shown = page["customers"] + page["kit"]
    assert [i["id"] for i in shown] == ids[2:4] and not any(i["pick"] for i in shown)
    assert {i["line"] for i in shown} == {"Said."}
    # the rest of the day is not asked about, nor the customer stories past the cap
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE summary IS NOT NULL")["n"] == 3
    assert len(asked) == 1  # only the pick's picture is fetched: only a pick's is stored


def test_also_reported_by_names_each_other_source_once():
    item = {"source_title": "r/one"}
    others = [
        {"source_title": "r/one", "url": "https://a.example/1"},
        {"source_title": "r/two", "url": "https://a.example/2"},
        {"source_title": "r/two", "url": "https://a.example/3"},
        {"source_title": "News", "url": "https://a.example/4"},
    ]
    assert [o["url"] for o in letter.distinct(item, others)] == [
        "https://a.example/2",
        "https://a.example/4",
    ]
