"""Sources and Profile on the phone: the pages' rules, in the phone's shapes."""

import pytest
from briefing import db as store

from . import data

FEED = {"kind": "rss", "url": "https://new.example/feed", "section": "ai", "limit": "5"}


def values(form):
    """What the phone sends for a form nobody typed in: empty fields left out."""
    fields = [f for g in form["groups"] for f in g["fields"]]
    return {f["name"]: f["value"] for f in fields if f["value"]} | {"seen": form["seen"]}


def test_sources_are_listed_with_the_pages_filters(made):
    c, db, _ = made
    good = data.source(db, "Good Feed", "https://user:key@good.example/rss?key=secret", "ai")
    bad = data.source(db, "Bad Feed", "https://bad.example/rss")
    data.items(db, good, data.entries(2))
    db.run(
        "UPDATE sources SET last_error = 'HTTP 503', fail_count = 3, enabled = 0, score = -2,"
        " capped = '2026-01-02 07:00:00 Stored the newest 60.' WHERE id = ?",
        bad,
    )
    said = c.get("/api/v1/sources")
    assert "secret" not in said.text and "user" not in said.text
    first, second = said.json()["items"]
    assert (first["title"], first["enabled"], first["score"]) == ("Bad Feed", False, "-2")
    assert first["problem"] == "HTTP 503 (3 times in a row)"
    assert first["note"] == "Fri 2 Jan 2026: Stored the newest 60."
    assert second["facts"] == "AI and coding agents · 2 in 24 hours, 2 in 7 days"
    assert second["address"] == "https://good.example/rss" and second["problem"] is None
    for query, title in (("failing=1", "Bad Feed"), ("enabled=on", "Good Feed")):
        (only,) = c.get(f"/api/v1/sources?{query}").json()["items"]
        assert only["title"] == title
    assert said.json()["notice"] is None
    data.source(db, "r/example", "r/example", kind="reddit")
    assert c.get("/api/v1/sources").json()["notice"].startswith("Reddit sources are not read")


def test_a_source_is_changed_by_its_form(made):
    c, db, _ = made
    sid = data.source(db)
    path = f"/api/v1/sources/{sid}"
    form = c.get("/api/v1/sources").json()["items"][0]["form"]
    assert c.put(path, json=values(form)).json() == {"message": "Nothing changed."}
    off = {k: v for k, v in values(form).items() if k != "enabled"} | {"section": "retro"}
    assert c.put(path, json=off).json() == {"message": "Saved."}
    row = db.one("SELECT enabled, section, limit_n, version FROM sources")
    assert tuple(row) == (0, "retro", 5, 2)
    stale = c.put(path, json=values(form))
    assert stale.status_code == 409 and stale.json()["form"]["seen"] == "2"
    assert db.one("SELECT enabled FROM sources")["enabled"] == 0
    now = values(stale.json()["form"])
    for wrong in ({"limit": "0"}, {"limit": "x"}, {"limit": ""}, {"section": "no"}, {"seen": ""}):
        assert c.put(path, json=now | wrong).status_code == 422, wrong
    assert c.put(path, json={"seen": "2"}).status_code == 422  # nothing is no change
    assert db.one("SELECT version FROM sources")["version"] == 2
    assert c.put("/api/v1/sources/99", json=now).status_code == 404
    assert c.put(f"/api/v1/sources/{2**63}", json=now).status_code in (404, 422)
    half = b'{"value": "a\\ud800", "seen": "1"}'  # of a pair, which no text column takes
    typed = {"content-type": "application/json"}
    assert c.put("/api/v1/profile/kit", content=half, headers=typed).status_code == 422


def test_a_source_is_added_once_it_can_be_read(made, monkeypatch):
    from briefing import fetch

    c, db, _ = made
    monkeypatch.setattr(fetch.Reader, "read", lambda _self, _src: ([], None, None))
    said = c.post("/api/v1/sources", json=FEED)
    assert said.status_code == 201 and said.json() == {"message": "Source added."}
    assert db.one("SELECT title, section FROM sources")["title"] == "https://new.example/feed"
    again = c.post("/api/v1/sources", json=FEED)
    assert again.status_code == 422 and again.json()["error"] == "That source is already listed."
    monkeypatch.setattr(fetch.Reader, "read", data.no_page)
    unread = c.post("/api/v1/sources", json=FEED | {"url": "https://no.example/x?key=secret"})
    assert unread.status_code == 422 and unread.json()["error"].startswith("It could not be read")
    assert "secret" not in unread.text
    assert c.post("/api/v1/sources", json={}).status_code == 422
    assert c.post("/api/v1/sources", json=FEED | {"url": 5}).status_code == 422
    assert db.one("SELECT COUNT(*) AS n FROM sources")["n"] == 1


def test_a_write_from_another_site_is_refused(made):
    c, db, _ = made
    away = {"Sec-Fetch-Site": "cross-site", "Origin": "https://elsewhere.example"}
    assert c.post("/api/v1/sources", json=FEED, headers=away).status_code == 403
    said = c.put("/api/v1/profile/kit", json={"value": "x", "seen": "1"}, headers=away)
    assert said.status_code == 403 and not store.lines(db, "kit")


def test_the_profile_is_read_and_saved(made):
    c, db, _ = made
    texts = {t["name"]: t for t in c.get("/api/v1/profile").json()["texts"]}
    assert list(texts) == list(store.TEXTS)
    kit = values(texts["kit"]["form"])
    path = "/api/v1/profile/kit"
    assert (
        c.put(path, json=kit | {"value": " Widgetd 4\r\nRouter 7 "}).json()["message"] == "Saved."
    )
    assert store.lines(db, "kit") == ["Widgetd 4", "Router 7"]
    stale = c.put(path, json=kit | {"value": "Lost"})
    assert stale.status_code == 409
    newest = stale.json()["form"]
    assert values(newest)["value"] == "Widgetd 4\nRouter 7" and newest["seen"] == "2"
    # the phone leaves "Lost" in the field: the newer text is read here, or the next save drops it
    assert newest["groups"][0]["fields"][0]["help"] == "Saved now:\nWidgetd 4\nRouter 7"
    assert c.put(path, json=values(newest)).json()["message"] == "Nothing changed."
    assert c.put(path, json={"seen": "2"}).json()["message"] == "Saved."  # emptied
    assert store.lines(db, "kit") == []
    assert c.put(path, json={"value": "x"}).status_code == 422
    assert c.put("/api/v1/profile/other", json=kit).status_code == 404


def test_the_profile_says_what_the_votes_taught(made):
    c, db, _ = made
    (item,) = data.items(db, data.source(db, section="ai"), data.entries(1))
    db.run("UPDATE items SET section = 'ai'")
    c.put(f"/api/v1/items/{item}/vote", json={"vote": "up", "seen": 1})
    found = c.get("/api/v1/profile").json()
    assert [g["title"] for g in found["learned"]] == ["Sources liked most", "Sections"]
    assert found["learned"][0]["rows"] == [{"label": "Example News", "value": "+1"}]
    assert found["learned"][1]["rows"][0]["label"] == "AI and coding agents"
    (vote,) = found["votes"]
    assert (vote["id"], vote["facts"]) == (item, "Good · Example News") and vote["at"]


@pytest.mark.parametrize("path", ["/profile", "/sources"])
def test_the_pages_still_draw(made, path):
    page = made[0].get(path)
    assert page.status_code == 200
    if path == "/profile":
        assert "The ranking model reads it every morning." in page.text
