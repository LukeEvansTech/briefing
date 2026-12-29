"""The search boxes: over an edition, the days, one day, the sources and everything."""

import pytest
from briefing import view

from .test_web import ORIGIN

DAY = "2026-12-10"


@pytest.fixture
def full(made):
    """A day of 120 items whose last one is the one searched for, and 60 days of editions."""
    c, db, _ = made
    for n, title in enumerate(("Example News", "Señal Weekly"), 1):
        db.run(
            "INSERT INTO sources (id, kind, title, url, section) VALUES (?, 'rss', ?, ?, 'ai')",
            n,
            title,
            f"https://feed{n}.example/rss",
        )
    for i in range(120):
        last = i == 119
        db.run(
            "INSERT INTO items (source_id, guid, url, title, text, fetched, day, rank)"
            " VALUES (?, ?, ?, ?, ?, '2026-12-10 06:00:00', ?, ?)",
            2 if last else 1,
            f"g{i}",
            f"https://news.example/{i}",
            "Pokémon cartridge found" if last else f"Filler {i:03d}",
            "In a Kubernetes cluster." if last else "",
            DAY,
            float(-i),
        )
    for n in range(60):
        day = f"2026-{n // 28 + 1:02d}-{n % 28 + 1:02d}"
        db.run("INSERT INTO days (day, built_at) VALUES (?, ?)", day, day)
        db.run(
            "INSERT INTO items (source_id, guid, url, title, fetched, day)"
            " VALUES (1, ?, 'https://news.example/x', 'Older', ?, ?)",
            day,
            day,
            day,
        )
    db.run("INSERT INTO days (day, built_at) VALUES (?, ?)", DAY, DAY)
    return c, db


@pytest.mark.parametrize("q", ["pokemon", "FOUND pokémon", "senal", "kubernetes cartridge"])
def test_a_story_past_the_days_first_page_is_found(full, q):
    c, _ = full
    assert "Pokémon" not in c.get(f"/days/{DAY}").text
    page = c.get(f"/days/{DAY}", params={"q": q}).text
    assert "Pokémon" in page and "Filler" not in page and 'id="head"' in page


def test_no_match_that_day_names_the_search(full):
    page = full[0].get(f"/days/{DAY}?q=pokemon+filler").text
    assert "Nothing matches “pokemon filler”" in page and 'id="results"' in page


def test_the_search_stays_in_the_pager(full):
    c, _ = full
    assert f"/days/{DAY}?q=filler&amp;page=2" in c.get(f"/days/{DAY}?q=filler").text
    assert "/days?q=2026&amp;page=2" in c.get("/days?q=2026").text
    assert "/search?q=fill&amp;page=2" in c.get("/search?q=fill").text


def test_a_day_past_the_first_page_is_found_by_its_name(full):
    c, _ = full
    assert "/days/2026-01-05" not in c.get("/days").text
    for q in ("5 january", "MONDAY jan 05", "2026-01-05", "2026-01-05 mon"):
        assert 'href="/days/2026-01-05"' in c.get("/days", params={"q": q}).text, q
    for q in ("2", "2 jan 2026"):
        page = c.get("/days", params={"q": q}).text
        assert "/days/2026-01-02" in page and "/days/2026-01-28" not in page, q
    nothing = c.get("/days?q=january+february").text
    assert "No edition matches “january february”" in nothing and 'id="results"' in nothing


@pytest.mark.parametrize("indexed", [True, False])
def test_everything_is_searched_as_a_word_is_typed(full, monkeypatch, indexed):
    c, _ = full
    if not indexed:  # an SQLite without its full-text index
        monkeypatch.setattr(view, "has_fts", lambda _db: False)
    for q in ("pok", "pokemon" if indexed else "Pokémon", "KUBER cart"):  # LIKE minds an accent
        page = c.get("/search", params={"q": q}).text
        assert "Pokémon" in page and "Filler" not in page, q
    nothing = c.get("/search?q=pokemon+filler").text
    assert "Nothing found for “pokemon filler”" in nothing and 'id="results"' in nothing


def test_a_whole_word_comes_before_a_newer_begun_one(full):
    c, db = full
    ids = [r["id"] for r in db.all("SELECT id FROM items ORDER BY id LIMIT 2")]
    for item, title, at in ((ids[0], "AI model", "2026-01-01"), (ids[1], "Aid sent", "2026-02-01")):
        db.run("UPDATE items SET title = ?, published = ? WHERE id = ?", title, at, item)
    page = c.get("/search?q=ai").text
    assert 0 < page.index("AI model") < page.index("Aid sent")
    assert "Pokémon" in c.get("/search", params={"q": "poke\u0301mon"}).text  # é as two letters


def test_saving_a_source_comes_back_to_the_search(full):
    c, db = full
    row = db.one("SELECT id, version FROM sources")
    r = c.post(
        f"/sources/{row['id']}/edit",
        data={"section": "ai", "limit": 5, "version": row["version"]},
        headers={**ORIGIN, "Referer": "http://testserver/sources?q=weekly"},
        follow_redirects=False,
    )
    assert r.headers["location"].startswith("/sources?q=weekly&note=")


def test_sources_are_searched_on_the_page_so_an_open_edit_is_kept(full):
    page = full[0].get("/sources?q=weekly").text
    assert 'data-find="source-list"' in page and "data-live" not in page
    assert 'data-q="Señal Weekly https://feed2.example/rss' in page
    assert 'data-q="Example News' in page  # the script hides it


def test_a_wide_sources_table_scrolls_inside_its_panel(full):
    page = full[0].get("/sources").text
    wrapper = '<div class="scroll" tabindex="0" role="region" aria-label="Sources"><table>'
    assert f'id="source-list">{wrapper}' in page and "</table></div></section>" in page


@pytest.mark.parametrize(
    "now, lands", [("/?q=pok", "/?q=pok&"), ("/", "/?"), ("/days", "/?q=old&")]
)
def test_a_vote_comes_back_to_the_search_now_on(full, now, lands):
    c, db = full
    row = db.one("SELECT id, version FROM items WHERE title LIKE 'Pok%'")
    r = c.post(
        f"/items/{row['id']}/vote",
        data={"rating": "good", "version": row["version"], "back": "/?q=old"},
        headers={**ORIGIN, "Referer": f"http://testserver{now}"},
        follow_redirects=False,
    )
    assert r.headers["location"] == f"{lands}note=saved#item-{row['id']}"


def test_an_edition_is_searched_by_its_stories_words(full):
    c, db = full
    db.run("UPDATE items SET pick = 1, lead = 1, why = 'Rare' WHERE title LIKE 'Pok%'")
    page = c.get("/").text
    assert 'data-find="edition"' in page and 'id="edition"' in page
    assert 'data-q="Pokémon cartridge found Señal Weekly Everything else Rare' in page


def test_the_phone_searches_everything_a_page_at_a_time(full):
    c, db = full
    first = c.get("/api/v1/search", params={"q": "fill"}).json()
    assert (first["page"], first["pages"], first["total"], len(first["items"])) == (1, 3, 119, 50)
    last = c.get("/api/v1/search?q=fill&page=3").json()
    assert len(last["items"]) == 19 and last["page"] == 3
    past = c.get("/api/v1/search?q=fill&page=4").json()
    assert past["items"] == [] and (past["page"], past["pages"]) == (4, 3)
    (item,) = c.get("/api/v1/search", params={"q": "pokemon cluster"}).json()["items"]
    assert item["title"] == "Pokémon cartridge found" and item["source"] == "Señal Weekly"
    assert (item["day"], item["day_title"]) == (DAY, "Thu 10 Dec 2026") and item["version"] == 1
    assert c.get("/api/v1/search?q=fill&page=0").status_code == 400
    db.run("UPDATE items SET story = 'one' WHERE title IN ('Filler 001', 'Filler 002')")
    (item,) = c.get("/api/v1/search", params={"q": "filler 001"}).json()["items"]
    assert item["more"] == "also reported by 1"


@pytest.mark.parametrize("q", ["", "  ", "nowhere", '"*'])
def test_a_phone_search_with_nothing_to_find_is_an_empty_page(full, q):
    found = full[0].get("/api/v1/search", params={"q": q}).json()
    assert found["items"] == [] and (found["total"], found["pages"]) == (0, 1)


def test_the_phone_lists_a_whole_day_with_the_pages_filters(full):
    c, db = full
    path = f"/api/v1/days/{DAY}"
    first = c.get(path).json()
    assert (first["page"], first["pages"], first["total"], len(first["items"])) == (1, 3, 120, 50)
    assert (first["title"], first["note"]) == ("Thu 10 Dec 2026", "not mailed")
    assert {i["group"] for i in first["items"]} == {"Everything else"}
    assert first["sections"][0] == {"value": "security", "label": "Security"}
    assert [s["label"] for s in first["sources"]] == ["Example News", "Señal Weekly"]
    assert c.get(path, params={"page": 4}).json()["items"] == []

    def titles(**query):
        return [i["title"] for i in c.get(path, params=query).json()["items"]]

    assert titles(q="pokemon") == titles(source="2") == ["Pokémon cartridge found"]
    chosen = db.one("SELECT id FROM items WHERE title = 'Filler 007'")["id"]
    db.run("UPDATE items SET pick = 1, vote = 'good', section = 'ai' WHERE id = ?", chosen)
    assert titles(picks="1") == titles(section="ai") == ["Filler 007"]
    assert not titles(picks="1", unvoted="1")
    for source in ("²", "9" * 20):  # not an id: no filter, as for a section not known
        assert c.get(path, params={"source": source}).json()["total"] == 120
    items = c.get(path).json()["items"]
    assert [i["group"] for i in items[:2]] == ["AI and coding agents", "Everything else"]


@pytest.mark.parametrize("day", ["2020-01-01", "today", "2026-12-10x"])
def test_a_day_with_no_edition_is_told_to_the_phone(full, day):
    said = full[0].get(f"/api/v1/days/{day}")
    assert said.status_code == 404 and said.json() == {"error": "No edition for that day."}
