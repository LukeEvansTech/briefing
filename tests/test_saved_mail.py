"""Rebuilding one day must preserve the selection behind a link already in an inbox."""

import re

from briefing import edition, letter
from briefing.db import open_db

from . import data
from .conftest import HOST
from .test_edition import answer, sorted_items

DAY = "2026-12-10"


def _settings(settings):
    return settings(
        BRIEFING_PUBLIC_URL=f"https://{HOST}",
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="from@example.test",
        BRIEFING_MAIL_TO="to@example.test",
    )


def _build(db, s, again=False):
    edition.run(
        db, s, day=DAY, model=data.Model(answer), read=lambda _: "", rebuild=again, mail=False
    )


def _ids(page):
    return [story["id"] for group in page["groups"] for story in group["items"]]


def test_a_rebuild_keeps_both_links_and_never_substitutes_the_newest(made, settings):
    client, db, _ = made
    s = _settings(settings)
    original = sorted_items(db, 1)
    links = []

    def send(*args):
        # The link already works in a different connection, even if the send never returns.
        path = args[6].splitlines()[1].removeprefix(f"Open in Briefing: https://{HOST}")
        target = client.get(path, follow_redirects=False).headers["location"]
        assert client.get("/api/v1" + target).status_code == 200
        links.append(path)
        return "sent"

    _build(db, s)
    assert not db.one("SELECT 1 FROM mail_editions")
    assert letter.deliver(db, s, DAY, send=send) == "sent"
    sid = data.source(db, "Later", "https://later.example/feed")
    new = data.items(db, sid, data.entries(1, prefix="Later"))[0]
    db.run(
        "UPDATE items SET sorted_at = fetched, section = 'ai', story = 'later' WHERE id = ?", new
    )
    _build(db, s, again=True)
    assert letter.deliver(db, s, DAY, send=send) == "sent"
    assert len(set(links)) == 2
    for n, expected in enumerate((original, [*original, new]), 1):
        path = f"/editions/{n}"
        web = client.get(links[n - 1], headers={"user-agent": "iPhone"})
        assert web.status_code == 200 and f"briefing://open?path=editions%2F{n}" in web.text
        assert [int(i) for i in re.findall(r'id="item-(\d+)"', web.text)] == expected
        assert "/vote" not in web.text and "Rate this story" in web.text
        assert _ids(client.get("/api/v1" + path).json()) == expected
    assert _ids(client.get("/api/v1/today").json()) == [*original, new]
    db.run("DELETE FROM sources WHERE id != ?", sid)
    for n, expected in [(1, []), (2, [new])]:
        page = client.get(f"/api/v1/editions/{n}").json()
        assert _ids(page) == expected
        assert "1 story from this email is no longer available." == page["note"]
        assert page["note"] in client.get(f"/editions/{n}").text
    for key in ("999", "1.5", "-1", "9" * 100):
        assert client.get(f"/editions/{key}").status_code == 404
        assert client.get(f"/api/v1/editions/{key}").status_code == 404


def test_a_rejected_retry_reuses_its_link_only_for_the_same_selection(made, settings):
    _, db, _ = made
    s = _settings(settings)
    ids = sorted_items(db, 3)
    _build(db, s)
    for _ in range(2):
        letter.deliver(open_db(db.path), s, DAY, send=lambda *_: "failed: SMTPRecipientsRefused")
    assert len(db.all("SELECT id FROM mail_editions")) == 1
    db.run("DELETE FROM items WHERE id = ?", ids[0])
    letter.deliver(db, s, DAY, send=lambda *_: "sent")
    assert len(db.all("SELECT id FROM mail_editions")) == 2
    assert letter.saved_mail(db, "1")["notice"]
    assert not letter.saved_mail(db, "2")["notice"]


def test_saved_groups_keep_their_lead_and_the_tag_from_a_related_report(made, settings):
    client, db, _ = made
    s = _settings(settings)
    lead, second = sorted_items(db, 2)
    _build(db, s)
    sid = data.source(db, "Bulletin", "https://bulletin.example/feed")
    alert = data.items(db, sid, data.entries(1, prefix="Alert"))[0]
    db.run(
        "UPDATE items SET day = ?, story = (SELECT story FROM items WHERE id = ?),"
        " kit = 'Widgetd 4', urgent = 1 WHERE id = ?",
        DAY,
        second,
        alert,
    )
    letter.deliver(db, s, DAY, send=lambda *_: "sent")
    db.run("UPDATE items SET lead = (id = ?), rank = -rank", second)
    page = client.get("/api/v1/editions/1").json()
    assert _ids(page) == [lead, second]
    first, kit = [g["items"][0] for g in page["groups"]]
    assert first["lead"] and not kit["lead"]
    assert kit["about"] == "Widgetd 4" and kit["tag"] == "Would have alerted"
    assert "Widgetd 4" in client.get("/editions/1").text
    db.run("DELETE FROM sources WHERE id = ?", sid)
    kept = client.get("/api/v1/editions/1").json()["groups"][1]["items"][0]
    assert not kept["about"] and not kept["tag"] and not kept["also"]


def test_long_mail_keeps_every_story_and_links_to_the_saved_edition(made, settings):
    client, db, _ = made
    s = _settings(settings)
    original = sorted_items(db, 1)
    _build(db, s)
    db.run("UPDATE items SET summary = ?", "界" * 35000)
    sent = []

    def capture(*args):
        sent.append(args[5])
        return "sent"

    assert letter.deliver(db, s, DAY, send=capture) == "sent"
    html = sent[0]
    assert len(html.encode()) < 102_000
    assert "1 item in this email" in html
    edition_link = f'href="https://{HOST}/open?to=%2Feditions%2F1&amp;phone=editions%2F1"'
    assert html.count(edition_link) == 2  # the button and "Read the full edition"
    assert html.count("Open in Briefing") == 1
    assert db.one("SELECT url FROM items")["url"] in html
    _build(db, s, again=True)
    assert _ids(client.get("/api/v1/editions/1").json()) == original


def test_a_tag_from_a_report_by_the_same_source_survives_in_the_saved_edition(made, settings):
    client, db, _ = made
    s = _settings(settings)
    _, second = sorted_items(db, 2)
    _build(db, s)
    sid = db.one("SELECT source_id FROM items WHERE id = ?", second)["source_id"]
    alert = data.items(db, sid, data.entries(1, prefix="Alert"))[
        -1
    ]  # the newest: the source carries the picks too
    db.run(
        "UPDATE items SET day = ?, story = (SELECT story FROM items WHERE id = ?),"
        " kit = 'Widgetd 4', urgent = 1 WHERE id = ?",
        DAY,
        second,
        alert,
    )
    page = letter.content(db, DAY)
    shown = next(i for i in [page["lead"], *page["kit"]] if i and i["id"] == second)
    assert shown["also"] == [] and shown["others"] == 0  # its own source is not named again
    letter.deliver(db, s, DAY, send=lambda *_: "sent")
    kit = client.get("/api/v1/editions/1").json()["groups"][1]["items"][0]
    assert kit["about"] == "Widgetd 4" and kit["tag"] == "Would have alerted"
    assert not kit["also"]
