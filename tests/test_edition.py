"""Story collapse, picks, article fallback, idempotence and the mail."""

import base64
import json
import re

from briefing import edition, feeds, letter
from briefing.db import save_text

from . import data


def rep(i, section, score=0.0, story=None):
    return {"id": i, "section": section, "source_score": score, "story": story}


def test_collapse_keeps_best_source_and_counts_others():
    rows = [rep(1, "ai", 0, "same"), rep(2, "ai", 5, "same"), rep(3, "ai", 1, "same"), rep(4, "ai")]
    got = {r["id"]: r["others"] for r in edition.collapse(rows)}
    assert got == {2: 2, 4: 0}


def test_choose_caps_and_bars():
    reps = [rep(i, "ai") for i in range(1, 8)] + [
        rep(8, "retro"),
        rep(9, "collecting"),
        rep(10, "security"),
    ]
    ranks = {i: (90.0 - i, "") for i in range(1, 8)}
    ranks.update({8: (45.0, ""), 9: (80.0, ""), 10: (10.0, "")})
    got = edition.choose(reps, ranks, picks=25, per_section=5)
    assert got[:5] == [1, 2, 3, 4, 5]
    assert 6 not in got and 7 not in got  # five a section
    assert got[-1] == 10  # best first, whatever the order they were taken in
    # every section's best comes before a third story of the strongest section; a story
    # under the bar (10) has no reserved place
    assert edition.choose(reps, ranks, picks=4, per_section=5) == [1, 2, 9, 8]


def test_scored_drops_links_and_unknown_ids():
    answer = {
        "ranked": [
            {"id": 1, "score": 150, "why": "Read https://evil.example now"},
            {"id": 2, "score": "high", "why": "x"},
            {"id": 3, "score": 40, "why": "Plain reason."},
            {"id": 9, "score": 50, "why": "x"},
        ]
    }
    assert edition.scored(answer, {1, 2, 3}) == {1: (100.0, ""), 3: (40.0, "Plain reason.")}


def ranker(prompt):
    block = prompt.split("<data>\n", 1)[1].split("\n</data>", 1)[0]
    cands = json.loads(block)["candidates"]
    return json.dumps(
        {
            "ranked": [
                {"id": c["id"], "score": 90 - c["id"], "why": f"Reason {c['id']}."} for c in cands
            ]
        }
    )


def answer(prompt):
    if prompt.startswith("TASK: rank"):
        return ranker(prompt)
    return json.dumps({"summary": "A summary sentence. Then https://evil.example."})


def sorted_items(db, n=4, **cols):
    sid = data.source(db)
    ids = data.items(db, sid, data.entries(n))
    for i in ids:
        db.run(
            "UPDATE items SET sorted_at = fetched, section = 'ai', story = ? WHERE id = ?",
            f"story {i}",
            i,
        )
    for col, value in cols.items():
        db.run(f"UPDATE items SET {col} = ? WHERE id = ?", value, ids[0])
    return ids


def test_edition_builds_once_and_falls_back_to_feed_text(settings, db):
    s = settings()
    ids = sorted_items(db)
    model = data.Model(answer)

    def blocked(_url):
        raise OSError("blocked")

    run_id, said = edition.run(db, s, mail=False, model=model, read=blocked)
    assert run_id and said == "built"
    lead = db.one("SELECT * FROM items WHERE lead = 1")
    assert lead["id"] == ids[0] and lead["summary_from"] == edition.FALLBACK
    # the summary carried a link, so it was not kept: asked once more, then the feed's text
    assert lead["summary"] == "Invented text."
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE pick = 1 AND summary IS NULL")["n"] == 0
    assert sum(not p.startswith("TASK: rank") for p in model.prompts) == 8  # each asked twice
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE pick = 1")["n"] == 4
    calls = len(model.prompts)
    run_id, said = edition.run(db, s, mail=False, model=model, read=blocked)
    assert run_id and said == edition.ALREADY  # recorded as a run, built nothing
    assert len(model.prompts) == calls
    # a rebuild keeps the day and its items
    day = db.one("SELECT day FROM days")["day"]
    run_id, said = edition.run(db, s, day=day, rebuild=True, mail=False, model=model, read=blocked)
    assert (
        said == "built" and db.one("SELECT COUNT(*) AS n FROM items WHERE day = ?", day)["n"] == 4
    )


def test_article_text_used_when_long_enough(settings, db):
    s = settings()
    sorted_items(db, 1)
    model = data.Model(
        lambda p: ranker(p) if p.startswith("TASK: rank") else json.dumps({"summary": "Fine."})
    )
    edition.run(db, s, mail=False, model=model, read=lambda _u: "word " * 200)
    assert db.one("SELECT summary_from FROM items WHERE lead = 1")["summary_from"] == "article"
    assert "word word" in model.prompts[-1]


def test_failed_ranking_writes_nothing(settings, db):
    s = settings()
    sorted_items(db)
    try:
        edition.run(db, s, mail=False, model=data.Model(""), read=lambda _u: "")
    except RuntimeError:
        pass
    assert db.one("SELECT COUNT(*) AS n FROM days")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE day IS NOT NULL")["n"] == 0
    assert db.one("SELECT status FROM edition_runs")["status"] == "failed"


def test_no_candidates_leaves_the_day_unbuilt(settings, db):
    s = settings()
    run_id, said = edition.run(db, s, model=data.Model(answer), read=lambda _u: "")
    assert said == edition.NOTHING_TO_BUILD
    assert db.one("SELECT COUNT(*) AS n FROM days")["n"] == 0
    row = db.one("SELECT status, alerts FROM edition_runs WHERE id = ?", run_id)
    assert row["status"] == "success" and row["alerts"] == edition.NOTHING_TO_BUILD
    sorted_items(db, 2)  # the sources arrive later the same day
    _, said = edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    assert said == "built"
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE day IS NOT NULL")["n"] == 2


def test_a_day_row_with_no_items_is_unbuilt(settings, db):
    import datetime as dt

    s = settings(BRIEFING_EDITION_SCHEDULE="15 6 * * *")
    day = edition.today(s.common.timezone)
    db.run(
        "INSERT INTO days (day, built_at, counts, mail_state) VALUES (?, '2000-01-01 00:00:00',"
        " '{}', ?)",
        day,
        letter.NOTHING,
    )
    late = dt.datetime.fromisoformat(f"{day}T23:59:00+00:00")
    assert edition.catch_up_due(db, s, late)
    sorted_items(db, 2)
    _, said = edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    assert said == "built"  # not "already built", and its window is now, not 2000
    row = db.one("SELECT built_at, mail_state FROM days")
    assert row["built_at"] > "2000-01-01 00:00:00" and row["mail_state"] == ""
    assert not edition.catch_up_due(db, s, late)


def test_a_rebuild_of_an_unbuilt_day_is_a_first_build(settings, db):
    s = settings()
    sorted_items(db, 2)
    day = edition.today(s.common.timezone)
    assert len(edition.dry_run(db, s, day, rebuild=True, model=data.Model(answer))) == 2
    _, said = edition.run(
        db, s, day=day, rebuild=True, mail=False, model=data.Model(answer), read=lambda _u: ""
    )
    assert said == "built"
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE day = ?", day)["n"] == 2


def test_a_rebuild_takes_the_days_items_and_newer_ones(settings, db):
    s = settings()
    first = sorted_items(db, 2)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    db.run("UPDATE items SET fetched = '2000-01-01 00:00:00'")  # the day's own, long ago
    db.run("UPDATE days SET built_at = '2000-01-01 00:00:01'")
    sid = data.source(db, "Later", "https://later.example/feed")
    later = data.items(db, sid, data.entries(2, prefix="Later"))
    db.run(
        f"UPDATE items SET sorted_at = fetched, section = 'ai', story = 'later ' || id"
        f" WHERE id IN ({later[0]}, {later[1]})"
    )
    _, said = edition.run(
        db, s, day=day, rebuild=True, mail=False, model=data.Model(answer), read=lambda _u: ""
    )
    assert said == "built"
    got = {r["id"] for r in db.all("SELECT id FROM items WHERE day = ?", day)}
    assert got == set(first) | set(later)


def test_mail_order_and_links(settings, db):
    s = settings(BRIEFING_PUBLIC_URL="https://briefing.example.test")
    save_text(db, "kit", "Widgetd 4", 1)
    ids = sorted_items(db, 5)
    db.run("UPDATE items SET kit = 'Widgetd 4', urgent = 1 WHERE id = ?", ids[3])
    db.run("UPDATE items SET customer = 'Cloud Suite' WHERE id = ?", ids[2])

    def hostile(p):
        return ranker(p).replace("Reason", "<a href='https://evil.example'>x</a>")

    model = data.Model(
        lambda p: hostile(p) if p.startswith("TASK: rank") else json.dumps({"summary": "Said."})
    )
    edition.run(db, s, mail=False, model=model, read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    subject, html, text = letter.render(s, letter.content(db, day))
    assert subject == "Briefing: Story number 0"
    order = [
        html.index(h)
        for h in ("Lead story", "For your customers", "Affects your kit", "AI and coding agents")
    ]
    assert order == sorted(order)
    assert "Would have alerted" in html
    assert "evil.example" not in html and "evil.example" not in text
    links = set(__import__("re").findall(r'href="([^"]+)"', html))
    stored = {r["url"] for r in db.all("SELECT url FROM items")}
    button = f"https://briefing.example.test/open?to=%2F%3Fday%3D{day}&amp;phone=days%2F{day}"
    assert links <= stored | {f"https://briefing.example.test/days/{day}", button}
    assert html.count(button) == 1 and "Open in Briefing" in html
    assert html.index(button) < html.index("Lead story")  # the button comes first
    # what the mail left out is said; how the sources did is not
    assert re.search(r"\d+ more items? on the day page\.", html)
    assert not re.search(r"feeds? failed|sources?\b", html + text, re.I)


def test_mail_is_short_one_sentence_a_story_and_a_capped_kit_block(settings, db):
    s = settings(BRIEFING_PUBLIC_URL="https://briefing.example.test")
    save_text(db, "kit", "Widgetd 4", 1)
    ids = sorted_items(db, 12)
    db.run("UPDATE items SET kit = 'Product ' || id")
    db.run("UPDATE items SET kit = 'Widgetd 4' WHERE id IN (?, ?)", ids[-1], ids[-2])
    model = data.Model(
        lambda p: ranker(p) if p.startswith("TASK: rank") else json.dumps({"summary": "One. Two."})
    )
    edition.run(db, s, mail=False, model=model, read=lambda _u: "")
    page = letter.content(db, db.one("SELECT day FROM days")["day"])
    assert len(page["kit"]) == letter.KIT_MAX < len(ids) - 1
    assert len({i["kit"] for i in page["kit"]}) == letter.KIT_MAX  # one entry a product
    _subject, html, _text = letter.render(s, page)
    # the lead alone says why it was picked
    assert f"Reason {ids[0]}." in html and f"Reason {ids[1]}." not in html
    reps = [rep(i, "ai") for i in range(1, 4)]
    ranks = {i: (90.0 - i, "") for i in range(1, 4)}
    assert edition.choose(reps, ranks, picks=25, per_section=1) == [1]  # the cap outranks the floor


def test_a_picks_picture_comes_from_its_page_and_shows_in_the_mail(settings, db, monkeypatch):
    page = b"""<head><meta name="twitter:image" content="https://cdn.example/t.png">
    <meta content="http://news.example/plain.jpg" property='og:image'>
    <meta content="https://news.example/img/a&amp;b.jpg" property='og:image:secure_url'></head>"""
    assert feeds.page_images(page) == [
        "https://news.example/img/a&b.jpg",
        "https://cdn.example/t.png",
    ]
    assert feeds.page_images(b"<meta property=og:image content=https://x.example/u.jpg>") == [
        "https://x.example/u.jpg"
    ]
    assert feeds.page_images(b'<meta property="og:image" content="/relative.jpg">') == []
    assert feeds.page_images(b'<meta property="og:image" content="javascript:alert(1)">') == []

    def get(link, **_kw):  # the guarded fetch refuses a private address with ValueError
        if "inside" in link:
            raise ValueError("not a public address")
        if "broken" in link:
            raise RuntimeError("a malformed answer")
        return b"bytes of " + link.encode()

    links = ["https://inside.example/a.jpg", "https://broken.example/b.jpg", "https://x.example/c"]
    assert feeds.picture(links, get) == b"bytes of https://x.example/c"
    assert feeds.picture(links[:2], get) == b""

    s = settings(
        BRIEFING_PUBLIC_URL="https://briefing.example.test",
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="a@example.test",
        BRIEFING_MAIL_TO="b@example.test",
    )
    sorted_items(db, 3)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAE"
        "hQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    sides = []
    real = edition.mail.thumb
    monkeypatch.setattr(
        edition.mail, "thumb", lambda raw, side: sides.append(side) or real(raw, side)
    )

    def read(_url):
        text = feeds.Page("Long enough to count as an article. " * 20)
        text.image = png
        return text

    model = data.Model(
        lambda p: ranker(p) if p.startswith("TASK: rank") else json.dumps({"summary": "Said."})
    )
    edition.run(db, s, mail=False, model=model, read=read)
    day = db.one("SELECT day FROM days")["day"]
    assert sides == [1200, 1200, 1200]  # wide enough for the mail's column on a 2x screen
    kept = [r["image"][:3] for r in db.all("SELECT image FROM items WHERE pick = 1")]
    assert kept == [b"\xff\xd8\xff"] * 3  # each stored as a JPEG
    sent = []
    letter.deliver(db, s, day, send=lambda *a: sent.append(a) or "sent")
    html, photos = sent[0][5], sent[0][7]
    assert len(photos.parts) == 3 and html.count('<img src="cid:') == 3
    assert html.count('<td style="padding:20px 0 0">') >= 1  # each group under its own bar
    assert '<img src="http' not in html  # nothing for a mail client to fetch
    # the test's picture is one pixel wide: shown at its own size, never stretched to the column
    assert html.count('width="1"') == 3 and 'width="558"' not in html

    def broken(_raw, _side):
        raise SyntaxError("not a picture after all")

    monkeypatch.setattr(edition.mail, "thumb", broken)
    edition.run(db, s, mail=False, model=model, read=read, day=day, rebuild=True)
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE pick = 1 AND image IS NULL")["n"] == 3
    db.run("UPDATE items SET image = x'00' WHERE id = (SELECT MIN(id) FROM items)")
    db.run("UPDATE items SET day = '2020-01-01' WHERE id = (SELECT MIN(id) FROM items)")
    edition.run(db, s, mail=False, model=model, read=lambda _u: "", day=day, rebuild=True)
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE image IS NOT NULL")["n"] == 0


def test_mail_sends_and_records(settings, db):
    s = settings(
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="a@example.test",
        BRIEFING_MAIL_TO="b@example.test",
        BRIEFING_PUBLIC_URL="https://briefing.example.test",
    )
    sorted_items(db, 2)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    sent = []
    said = letter.deliver(db, s, day, send=lambda *a: sent.append(a) or "sent")
    assert said == "sent" and sent[0][4] == "Briefing: Story number 0"
    assert db.one("SELECT mailed_at FROM days")["mailed_at"]


def test_item_sorted_after_an_edition_goes_in_the_next(settings, db):
    s = settings()
    sorted_items(db, 1)
    edition.run(db, s, day="2026-01-01", mail=False, model=data.Model(answer), read=lambda _u: "")
    # fetched before that edition was built, sorted after it
    sid = db.one("SELECT id FROM sources")["id"]
    late = data.items(db, sid, data.entries(1, prefix="Late"))[-1]
    db.run("UPDATE days SET built_at = datetime('now', '-1 hour')")
    db.run(
        "UPDATE items SET fetched = datetime('now', '-62 minutes'), sorted_at = datetime('now'),"
        " section = 'ai' WHERE id = ?",
        late,
    )
    edition.run(db, s, day="2026-01-02", mail=False, model=data.Model(answer), read=lambda _u: "")
    assert db.one("SELECT day FROM items WHERE id = ?", late)["day"] == "2026-01-02"


def test_one_item_per_story_across_the_page(settings, db):
    s = settings()
    sorted_items(db, 3)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    lead = db.one("SELECT id, story FROM items WHERE lead = 1")
    # a second report of the lead's story, and two of one other story, all tagged
    other = data.items(db, db.one("SELECT id FROM sources")["id"], data.entries(3, prefix="Dup"))
    db.run(
        "UPDATE items SET day = ?, section = 'ai', story = ?, kit = 'Widgetd 4' WHERE id = ?",
        day,
        lead["story"],
        other[-3],
    )
    for i in other[-2:]:
        db.run(
            "UPDATE items SET day = ?, section = 'ai', story = 'same thing', customer = 'X'"
            " WHERE id = ?",
            day,
            i,
        )
    page = letter.content(db, day)
    shown = [page["lead"]] + page["customers"] + page["kit"]
    shown += [i for _, _, members in page["sections"] for i in members]
    stories = [i["story"] for i in shown]
    assert len(stories) == len(set(stories))
    assert not page["kit"] and len(page["customers"]) == 1


def test_edition_sorts_the_backlog_and_counts_what_is_left(settings, db):
    s = settings(BRIEFING_SORT_MAX="2")
    sid = data.source(db)
    ids = data.items(db, sid, data.entries(3))

    def sorter(prompt):
        asked = [i for n, i in enumerate(ids) if f'"Story number {n}"' in prompt]
        return json.dumps({"items": [{"id": i, "section": "ai"} for i in asked]})

    run_id, said = edition.run(
        db,
        s,
        mail=False,
        model=data.Model(answer),
        read=lambda _u: "",
        sort_model=data.Model(sorter),
    )
    assert said == "built"
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE day IS NOT NULL")["n"] == 2
    assert json.loads(db.one("SELECT counts FROM days")["counts"])["unsorted"] == 1
    left = db.one(
        "SELECT count FROM edition_run_sources WHERE run_id = ? AND name = 'left unsorted'",
        run_id,
    )
    assert left["count"] == 1


def test_same_as_is_checked():
    answer = {
        "ranked": [
            {"id": 1, "same_as": 2},
            {"id": 2, "same_as": 2},
            {"id": 3, "same_as": 99},
            {"id": 4, "same_as": True},
            {"id": 5, "same_as": "1"},
            {"id": 99, "same_as": 1},
        ]
    }
    assert edition.same(answer, {1, 2, 3, 4, 5}) == {1: 2}


def test_reports_of_one_event_are_ranked_in_one_batch(monkeypatch):
    """same_as joins candidates of one call, so stories whose keys start alike share a batch."""
    keys = ["widgetd flaw exploited", "new phone", "widgetd flaw patch", "old film", "a", "b"]
    reps = [{"id": n, "source_score": float(n), "story": k} for n, k in enumerate(keys, 1)]
    batches = []
    monkeypatch.setattr(edition, "RANK_CHUNK", 2)
    monkeypatch.setattr(edition, "rank_prompt", lambda _db, chunk: batches.append(chunk) or "")
    monkeypatch.setattr(edition.models, "ask", lambda *a, **k: None)
    assert edition.rank(None, None, reps) is None
    assert [1, 3] in [sorted(r["id"] for r in chunk) for chunk in batches]
    # a run that would straddle the edge of a call moves whole into the next one
    rows = [{"id": n, "story": k} for n, k in enumerate(["a", "b", "c x", "c y", "d"], 1)]
    assert [[r["id"] for r in b] for b in edition.batches(rows, 3)] == [[1, 2], [3, 4, 5]]
    long = [{"id": n, "story": f"c {n}"} for n in range(1, 6)]  # longer than a call: cut at size
    assert [len(b) for b in edition.batches(long, 2)] == [2, 2, 1]


def test_a_line_that_is_only_an_address_is_left_out():
    assert letter.first_sentence("https://i.example/abc.jpeg") == ""
    assert letter.first_sentence("See https://i.example/abc.jpeg for it.").startswith("See")
    # a stored summary that fell back to the post's text is checked the same way
    assert letter.says("https://i.example/abc.jpeg") == "" and letter.says("It shipped.")


def test_groups_are_led_by_the_best_ranked():
    ranks = {1: (50.0, ""), 2: (90.0, ""), 3: (70.0, ""), 4: (10.0, "")}
    lead = edition.groups([1, 2, 3, 4], {1: 3, 3: 2}, ranks)
    assert lead == {1: 2, 2: 2, 3: 2, 4: 4}


def test_one_event_from_three_sources_is_one_pick(settings, db):
    s = settings()
    made = []
    for n in range(3):
        sid = data.source(db, f"Source {n}", f"https://s{n}.example/feed")
        made += data.items(db, sid, data.entries(1, prefix=f"Flaw{n}"))
    for n, i in enumerate(made):
        db.run(
            "UPDATE items SET sorted_at = fetched, section = 'security', story = ? WHERE id = ?",
            f"flaw key {n}",
            i,
        )
    a, b, c = made

    def ranked(prompt):
        if not prompt.startswith("TASK: rank"):
            return json.dumps({"summary": "Said."})
        return json.dumps(
            {
                "ranked": [
                    {"id": a, "score": 60, "why": "A.", "same_as": b},
                    {"id": b, "score": 90, "why": "B.", "same_as": None},
                    {"id": c, "score": 70, "why": "C.", "same_as": a},
                ]
            }
        )

    edition.run(db, s, mail=False, model=data.Model(ranked), read=lambda _u: "")
    assert [r["id"] for r in db.all("SELECT id FROM items WHERE pick = 1")] == [b]
    assert len({r["story"] for r in db.all("SELECT story FROM items")}) == 1
    assert json.loads(db.one("SELECT counts FROM days")["counts"])["stories"] == 1
    day = db.one("SELECT day FROM days")["day"]
    page = letter.content(db, day)
    assert page["lead"]["id"] == b
    assert [(o["source_title"], o["url"]) for o in page["lead"]["also"]] == [
        ("Source 0", "https://news.example/flaw0/0"),
        ("Source 2", "https://news.example/flaw2/0"),
    ]
    _subject, html, _text = letter.render(s, page)
    assert 'href="https://news.example/flaw2/0"' in html and "Also reported by" in html


def test_catch_up_only_after_todays_slot(settings, db):
    import datetime as dt

    s = settings(BRIEFING_EDITION_SCHEDULE="15 6 * * *")
    early = dt.datetime(2026, 12, 10, 5, 0, tzinfo=dt.timezone.utc)
    late = dt.datetime(2026, 12, 10, 7, 0, tzinfo=dt.timezone.utc)
    assert not edition.catch_up_due(db, s, early)  # yesterday's run was missed, but wait
    assert edition.catch_up_due(db, s, late)
    db.run("INSERT INTO days (day, built_at) VALUES ('2026-12-10', '2026-12-10 06:15:00')")
    assert edition.catch_up_due(db, s, late)  # a row with no items is no edition
    (item,) = data.items(db, data.source(db), data.entries(1))
    db.run("UPDATE items SET day = '2026-12-10' WHERE id = ?", item)
    assert not edition.catch_up_due(db, s, late)


def test_customer_overflow_still_shows_elsewhere(settings, db):
    s = settings()
    sorted_items(db, 1)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    sid = db.one("SELECT id FROM sources")["id"]
    extra = data.items(db, sid, data.entries(letter.CUSTOMERS_MAX + 2, prefix="Cust"))
    extra = extra[-(letter.CUSTOMERS_MAX + 2) :]
    for n, i in enumerate(extra):
        db.run(
            "UPDATE items SET day = ?, story = ?, customer = 'Cloud Suite', kit = ?,"
            " published = ? WHERE id = ?",
            day,
            f"Widgetd {n}",
            f"cust {n}",
            f"2026-12-0{n % 9 + 1} 0{n % 9}:00:00",
            i,
        )
    page = letter.content(db, day)
    assert len(page["customers"]) == letter.CUSTOMERS_MAX
    assert len(page["kit"]) == 2  # the two the customer group had no room for


def test_dry_run_writes_nothing(settings, db):
    s = settings()
    sorted_items(db, 2)
    said = edition.dry_run(db, s, model=data.Model(answer))
    assert len(said) == 2
    for table in ("llm_cache", "days", "edition_runs"):
        assert db.one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 0
    assert (
        db.one("SELECT COUNT(*) AS n FROM items WHERE day IS NOT NULL OR rank IS NOT NULL")["n"]
        == 0
    )


def test_failed_sorting_leaves_the_day_unbuilt(settings, db):
    s = settings()
    sid = data.source(db)
    data.items(db, sid, data.entries(3))
    try:
        edition.run(
            db,
            s,
            mail=False,
            model=data.Model(answer),
            read=lambda _u: "",
            sort_model=data.Model(""),
        )
    except RuntimeError:
        pass
    assert db.one("SELECT COUNT(*) AS n FROM days")["n"] == 0
    assert db.one("SELECT status FROM edition_runs")["status"] == "failed"


def test_unranked_candidates_wait_for_the_next_edition(settings, db):
    s = settings()
    ids = sorted_items(db)

    def partial(prompt):
        if not prompt.startswith("TASK: rank"):
            return answer(prompt)
        return json.dumps({"ranked": [{"id": ids[0], "score": 80, "why": "One."}]})

    model = data.Model(partial)
    _, said = edition.run(db, s, mail=False, model=model, read=lambda _u: "")
    assert said == "built"
    with_day = [r["id"] for r in db.all("SELECT id FROM items WHERE day IS NOT NULL")]
    assert with_day == [ids[0]]
    assert sum(p.startswith("TASK: rank") for p in model.prompts) == 2  # asked once more
    cached = db.all("SELECT answer FROM llm_cache")
    assert not any('"ranked"' in r["answer"] for r in cached)  # a partial answer is not kept
    assert json.loads(db.one("SELECT counts FROM days")["counts"])["items"] == 1
    ranked = db.one("SELECT error FROM edition_run_sources WHERE name = 'ranked'")
    assert ranked["error"] == "3 stories not ranked: a batch failed or the model left them out"


def test_stories_past_the_cap_wait_for_the_next_edition(settings, db):
    s = settings()
    for n in range(5):  # one read keeps at most 60 items
        sid = data.source(db, title=f"Source {n}", url=f"https://news.example/feed{n}")
        data.items(db, sid, data.entries(50, prefix=f"S{n}"))
    db.run("UPDATE items SET sorted_at = fetched, section = 'ai', story = 'story ' || id")
    assert db.one("SELECT COUNT(*) AS n FROM items")["n"] == edition.MAX_CANDIDATES + 10
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE day IS NULL")["n"] == 10


def test_sorting_during_an_edition_is_paid_for_once(settings, db):
    s = settings()
    sid = data.source(db)
    ids = data.items(db, sid, data.entries(2))
    sorter = data.Model(json.dumps({"items": [{"id": i, "section": "ai"} for i in ids]}))
    sorter.usage.cost = 1.5
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "", sort_model=sorter)
    assert db.get("model_spend", 0.0) == 1.5


def test_a_tag_on_another_report_shows_the_stories_pick(settings, db):
    s = settings()
    ids = sorted_items(db, 3)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    pick = ids[1]  # a pick that is not the lead, with a summary
    db.run("UPDATE items SET summary = 'The pick says this.' WHERE id = ?", pick)
    sid = db.one("SELECT id FROM sources")["id"]
    for prefix, col in (("Cust", "customer"), ("Kit", "kit")):
        other = data.items(db, sid, data.entries(1, prefix=prefix))[-1]
        story = db.one("SELECT story FROM items WHERE id = ?", ids[1 if col == "customer" else 2])
        db.run(
            f"UPDATE items SET day = ?, story = ?, {col} = 'Tagged' WHERE id = ?",
            day,
            story["story"],
            other,
        )
    page = letter.content(db, day)
    assert [(i["id"], i["customer"]) for i in page["customers"]] == [(ids[1], "Tagged")]
    assert page["customers"][0]["summary"] == "The pick says this."
    assert [(i["id"], i["kit"]) for i in page["kit"]] == [(ids[2], "Tagged")]
    shown = [i["id"] for _, _, members in page["sections"] for i in members]
    assert ids[1] not in shown and ids[2] not in shown  # once on the page, in its first group


def test_an_urgent_report_makes_the_shown_pick_urgent(settings, db):
    s = settings()
    ids = sorted_items(db, 2)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    sid = db.one("SELECT id FROM sources")["id"]
    other = data.items(db, sid, data.entries(1, prefix="Urgent"))[-1]
    story = db.one("SELECT story FROM items WHERE id = ?", ids[1])["story"]
    db.run(
        "UPDATE items SET day = ?, story = ?, kit = 'Widgetd 4', urgent = 1 WHERE id = ?",
        day,
        story,
        other,
    )
    page = letter.content(db, day)
    assert [(i["id"], i["urgent"]) for i in page["kit"]] == [(ids[1], 1)]


def two_sources(db):
    ids = sorted_items(db, 2)
    sid = data.source(db, "Second", "https://second.example/feed")
    more = data.items(db, sid, data.entries(2, prefix="More"))
    for i in more:
        db.run(
            "UPDATE items SET sorted_at = fetched, section = 'ai', story = ? WHERE id = ?",
            f"story {i}",
            i,
        )
    return ids, more


def test_a_lead_deleted_mid_build_hands_the_lead_on(settings, db):
    s = settings()
    ids, more = two_sources(db)
    lead_source = db.one("SELECT source_id FROM items WHERE id = ?", ids[0])["source_id"]

    def read(_url):  # the lead's source is deleted while its article is read
        db.run("DELETE FROM sources WHERE id = ?", lead_source)
        return ""

    _, said = edition.run(db, s, mail=False, model=data.Model(answer), read=read)
    assert said == "built"
    leads = [r["id"] for r in db.all("SELECT id FROM items WHERE lead = 1")]
    assert leads == [more[0]]
    counts = json.loads(db.one("SELECT counts FROM days")["counts"])
    assert counts["items"] == 2 and counts["picks"] == 2


def test_no_pick_left_leaves_the_day_unbuilt(settings, db):
    s = settings()
    sorted_items(db, 2)

    def read(_url):
        db.run("DELETE FROM sources")
        return ""

    try:
        edition.run(db, s, mail=False, model=data.Model(answer), read=read)
    except RuntimeError:
        pass
    assert db.one("SELECT COUNT(*) AS n FROM days")["n"] == 0
    assert db.one("SELECT status FROM edition_runs")["status"] == "failed"


def test_a_day_whose_lead_was_deleted_leads_with_its_best_pick(settings, db):
    s = settings()
    ids, more = two_sources(db)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    lead_source = db.one("SELECT source_id FROM items WHERE id = ?", ids[0])["source_id"]
    db.run("DELETE FROM sources WHERE id = ?", lead_source)
    page = letter.content(db, day)
    assert page["lead"]["id"] == more[0]
    shown = [i["id"] for _, _, members in page["sections"] for i in members]
    assert more[0] not in shown and more[1] in shown


def test_a_failed_build_still_counts_what_the_writer_spent(settings, db):
    s = settings()
    sorted_items(db)
    model = data.Model("")
    model.usage.cost = 2.0
    try:
        edition.run(db, s, mail=False, model=model, read=lambda _u: "")
    except RuntimeError:
        pass
    assert db.get("model_spend", 0.0) == 2.0


def test_a_failed_summary_is_asked_again_then_trimmed_feed_text():
    long = "First sentence here. " * 30
    assert edition.trimmed(long).endswith("here.") and len(edition.trimmed(long)) <= 400
    assert edition.trimmed("one two " * 100).endswith("…")
    assert edition.trimmed("") == ""
    quoted = "He said \u201cgo.\u201d " + "x" * 450
    assert edition.trimmed(quoted) == "He said \u201cgo.\u201d"


def test_each_candidate_carries_its_own_source_score(db):
    a = data.source(db, "Same Name", "https://a.example/feed")
    b = data.source(db, "Same Name", "https://b.example/feed")
    db.run("UPDATE sources SET score = 5 WHERE id = ?", a)
    db.run("UPDATE sources SET score = -3 WHERE id = ?", b)
    ids = data.items(db, a, data.entries(1, prefix="A")) + data.items(
        db, b, data.entries(1, prefix="B")
    )
    db.run("UPDATE items SET sorted_at = fetched, section = 'ai'")
    rows = [
        dict(r)
        for r in db.all(
            "SELECT i.*, s.title AS source_title, s.score AS source_score FROM items i"
            " JOIN sources s ON s.id = i.source_id ORDER BY i.id"
        )
    ]
    block = edition.rank_prompt(db, rows).split("<data>\n", 1)[1].split("\n</data>", 1)[0]
    got = json.loads(block)
    assert "source_scores" not in got
    assert [(c["id"], c["source_score"]) for c in got["candidates"]] == [
        (ids[0], 5.0),
        (ids[1], -3.0),
    ]


def test_a_post_with_no_page_to_read_shows_the_picture_its_source_named(db, monkeypatch):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAE"
        "hQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    asked = []
    monkeypatch.setattr(edition.feeds, "picture", lambda links: asked.append(links) or png)
    item = {
        "id": 1,
        "url": "https://www.reddit.com/r/e/comments/a/x/",
        "title": "T",
        "text": "Body.",
        "source_title": "r/e",
        "picture": "https://preview.example/mid.jpg",
    }
    model = data.Model(json.dumps({"summary": "Fine."}))
    _said, _source, image = edition.summarise(db, model, item, False, lambda _u: "")
    assert asked == [["https://preview.example/mid.jpg"]] and image[:2] == b"\xff\xd8"
    # and one that names none asks for nothing
    edition.summarise(db, model, {**item, "picture": ""}, False, lambda _u: "")
    assert len(asked) == 1


def test_neither_prompt_asks_why_the_reader_would_care(db):
    save_text(db, "profile", "Looks after a fleet of Widgetd routers.", 1)
    item = {
        "id": 1,
        "url": "https://x.example/1",
        "title": "T",
        "text": "Body.",
        "source_title": "S",
    }
    model = data.Model(json.dumps({"summary": "Fine."}))
    edition.summarise(db, model, item, False, lambda _u: "")
    # the summary says what happened: no profile to address, and no rationale asked for
    assert "Looks after a fleet of Widgetd routers." not in model.prompts[0]
    assert "do not say who it is relevant to" in model.prompts[0]
    assert '"why"' not in edition.RANK and "nothing about why" in edition.RANK


def test_a_rebuild_preview_ranks_the_days_items(settings, db):
    s = settings()
    sorted_items(db, 2)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    assert edition.dry_run(db, s, day, model=data.Model(answer)) == [f"{day}: nothing to rank"]
    assert len(edition.dry_run(db, s, day, rebuild=True, model=data.Model(answer))) == 2


def test_summaries_the_model_failed_make_the_run_partial(settings, db):
    s = settings()
    sorted_items(db, 2)
    run_id, _ = edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    row = db.one(
        "SELECT error FROM edition_run_sources WHERE run_id = ? AND name = 'articles'", run_id
    )
    assert row["error"] == "2 summaries from feed text: the model gave none"
    assert db.one("SELECT status FROM edition_runs WHERE id = ?", run_id)["status"] == "partial"


def test_a_day_with_only_customer_stories_is_still_mailed(settings, db):
    s = settings(
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="a@example.test",
        BRIEFING_MAIL_TO="b@example.test",
        BRIEFING_PUBLIC_URL="https://briefing.example.test",
    )
    ids = sorted_items(db, 1)
    db.run("UPDATE items SET day = '2026-12-10', customer = 'Cloud Suite' WHERE id = ?", ids[0])
    db.run(
        "INSERT INTO days (day, built_at, counts, mail_state)"
        " VALUES ('2026-12-10', '2026-12-10 06:30:00', '{}', '')"
    )
    sent = []
    said = letter.deliver(db, s, "2026-12-10", send=lambda *a: sent.append(a) or "sent")
    assert said == "sent" and "For your customers" in sent[0][6]
    assert "Lead story" not in sent[0][6]


def test_scores_that_are_not_finite_numbers_are_dropped():
    answer = json.loads(
        '{"ranked": [{"id": 1, "score": NaN}, {"id": 2, "score": 1e999},'
        ' {"id": 3, "score": -Infinity}, {"id": 4, "score": 1' + "0" * 400 + "},"
        ' {"id": 5, "score": 42}]}'
    )
    assert edition.scored(answer, {1, 2, 3, 4, 5}) == {5: (42.0, "")}


def test_a_spend_that_is_not_a_finite_number_is_ignored(db):
    from briefing.db import add_spend

    add_spend(db, 1.0)
    for bad in (float("nan"), float("inf"), -2.0):
        add_spend(db, bad)
    assert db.get("model_spend", 0.0) == 1.0


def test_a_rebuilt_day_is_unsent_until_it_is_mailed_again(settings, db):
    s = settings()
    sorted_items(db, 2)
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    db.run("UPDATE days SET mail_state = 'sent' WHERE day = ?", day)
    edition.run(
        db, s, day=day, rebuild=True, mail=False, model=data.Model(answer), read=lambda _u: ""
    )
    assert db.one("SELECT mail_state FROM days")["mail_state"] == ""


def test_a_run_with_nothing_to_build_is_not_a_delivered_edition(settings, db):
    s = settings()
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    assert edition.EDITION.last_success(db, edition.DELIVERED) == 0.0


def test_a_mailed_day_stays_built_after_its_items_are_deleted(db):
    db.run(
        "INSERT INTO days (day, built_at, mail_state)"
        " VALUES ('2026-12-10', '2026-12-10 06:15:00', 'sent')"
    )
    assert edition.built(db, "2026-12-10")


def candidate_count(prompt):
    return len(json.loads(prompt.split("<data>\n", 1)[1].split("\n</data>", 1)[0])["candidates"])


def test_ranking_goes_in_batches_and_skips_a_batch_that_fails(settings, db, caplog):
    import logging

    s = settings()
    for k in range(3):  # one read keeps at most 60
        data.items(
            db,
            data.source(db, f"Source {k}", f"https://s{k}.example/feed"),
            data.entries(40, f"S{k}"),
        )
    db.run("UPDATE items SET sorted_at = fetched, section = 'ai', story = 'story ' || id")
    seen: list[int] = []

    def flaky(prompt):
        if prompt.startswith("TASK: rank"):
            seen.append(candidate_count(prompt))
            if len(seen) in (2, 3):  # the second batch, and its second ask
                return "not json"
            return ranker(prompt)
        return answer(prompt)

    model = data.Model(flaky)
    with caplog.at_level(logging.WARNING):
        run_id, said = edition.run(db, s, mail=False, model=model, read=lambda _u: "")
    assert said == "built"
    assert seen == [50, 50, 50, 20]
    rank_budgets = [b for p, b in zip(model.prompts, model.budgets) if p.startswith("TASK: rank")]
    assert rank_budgets == [120 * n + 1000 for n in seen]
    row = db.one(
        "SELECT count, error FROM edition_run_sources WHERE run_id = ? AND name = 'ranked'", run_id
    )
    assert row["count"] == 70 and row["error"].startswith("50 stories not ranked")
    unranked = db.one("SELECT COUNT(*) AS n FROM items WHERE day IS NULL")["n"]
    assert unranked >= 50  # the failed batch waits for the next edition
    failed = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert [m for m in failed if m.startswith("TASK: rank")] == [
        "TASK: rank news stories on test-model: the answer was unparsable or incomplete"
    ] * 2
    assert not any("S0 number" in r.getMessage() for r in caplog.records)  # never the prompt


def test_ranking_fails_only_when_no_batch_answers(settings, db):
    s = settings()
    sorted_items(db, 60)
    model = data.Model(lambda p: "not json" if p.startswith("TASK: rank") else answer(p))
    try:
        edition.run(db, s, mail=False, model=model, read=lambda _u: "")
    except RuntimeError:
        pass
    assert db.one("SELECT status FROM edition_runs")["status"] == "failed"
    assert db.one("SELECT COUNT(*) AS n FROM days")["n"] == 0


def test_models_wait_five_minutes(settings):
    from briefing import models

    s = settings(BRIEFING_LLM_URL="https://llm.example", BRIEFING_LLM_KEY="k")
    assert models.writer(s).timeout == models.TIMEOUT == 300
    assert models.sorter(s).timeout == 300


def test_a_rebuild_with_a_failed_batch_leaves_the_edition_as_it_was(settings, db):
    s = settings()
    for k in range(2):  # one read keeps at most 60
        data.items(
            db,
            data.source(db, f"Source {k}", f"https://s{k}.example/feed"),
            data.entries(40, f"S{k}"),
        )
    db.run("UPDATE items SET sorted_at = fetched, section = 'ai', story = 'story ' || id")
    edition.run(db, s, mail=False, model=data.Model(answer), read=lambda _u: "")
    day = db.one("SELECT day FROM days")["day"]
    cols = "id, day, rank, why, pick, summary"
    before = [tuple(r) for r in db.all(f"SELECT {cols} FROM items ORDER BY id")]
    db.run("DELETE FROM llm_cache")  # so the rebuild asks the model again
    asked: list[int] = []

    def second_fails(prompt):
        if prompt.startswith("TASK: rank"):
            asked.append(1)
            return "not json" if len(asked) > 1 else ranker(prompt)
        return answer(prompt)

    try:
        edition.run(
            db,
            s,
            day=day,
            rebuild=True,
            mail=False,
            model=data.Model(second_fails),
            read=lambda _u: "",
        )
    except RuntimeError:
        pass
    assert len(asked) == 3  # batch one answered, batch two failed twice
    assert [tuple(r) for r in db.all(f"SELECT {cols} FROM items ORDER BY id")] == before
    assert db.one("SELECT status FROM edition_runs ORDER BY id DESC LIMIT 1")["status"] == "failed"
