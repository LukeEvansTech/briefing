"""What the pages read: one function per page, so the routes stay thin."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any

from fieldkit import find, pages
from fieldkit.db import DB

from . import db as store
from . import letter
from .config import LABELS, SLUGS
from .db import has_fts
from .sources import shown

PER_PAGE = 50
ORDER = " ".join(f"WHEN '{s}' THEN {n}" for n, s in enumerate(SLUGS))  # slugs, never input
LABEL = " ".join(f"WHEN '{s}' THEN '{label}'" for s, label in LABELS.items())  # fixed, never input
WORD = re.compile(r"\w+", re.U)


def day_page_of(db: DB, day: str, item_id: int) -> int | None:
    """The page of the unfiltered day that shows the item, or None when it is not that day's."""
    ids = [
        r["id"]
        for r in db.all(
            f"SELECT i.id FROM items i WHERE i.day = ? ORDER BY CASE COALESCE(i.section, 'other')"  # nosec B608
            f" {ORDER} END, i.pick DESC, i.rank DESC, i.id",
            day,
        )
    ]
    return ids.index(item_id) // PER_PAGE + 1 if item_id in ids else None


def day_items(db: DB, day: str, q: Any, page: int) -> dict:
    """Everything a day carries, grouped by section (picks first), with the page's filters."""
    where: list[str] = ["i.day = ?"]
    args: list[Any] = [day]
    section, source = q.get("section", ""), q.get("source", "")
    if section in SLUGS:
        where.append("COALESCE(i.section, 'other') = ?")
        args.append(section)
    if source.isascii() and source.isdigit() and len(source) < 10:
        where.append("i.source_id = ?")
        args.append(int(source))
    if q.get("picks"):
        where.append("i.pick = 1")
    if q.get("unvoted"):
        where.append("i.vote IS NULL")
    if q.get("q"):
        where.append(
            "found(?, i.title, s.title, i.kit, i.customer, i.summary, i.why, i.text,"
            f" CASE COALESCE(i.section, 'other') {LABEL} END)"
        )
        args.append(q["q"])
    cond = " AND ".join(where)  # fixed pieces; values are bound
    total = db.one(
        "SELECT COUNT(*) AS n FROM items i JOIN sources s ON s.id = i.source_id"  # nosec B608
        f" WHERE {cond}",
        *args,
    )["n"]
    pg = pages.pager(page, PER_PAGE, total)
    rows = db.all(
        f"{letter.ITEM_SQL} WHERE {cond} ORDER BY CASE COALESCE(i.section, 'other') {ORDER} END,"  # nosec B608
        " i.pick DESC, i.rank DESC, i.id LIMIT ? OFFSET ?",
        *args,
        PER_PAGE,
        pg.offset,
    )
    groups: list[tuple[str, list[dict]]] = []
    for r in rows:
        label = LABELS.get(r["section"] or "other", LABELS["other"])
        if not groups or groups[-1][0] != label:
            groups.append((label, []))
        groups[-1][1].append(letter._item(r))  # pylint: disable=protected-access
    day_sources = db.all(
        "SELECT DISTINCT s.id, s.title FROM items i JOIN sources s ON s.id = i.source_id"
        " WHERE i.day = ? ORDER BY s.title",
        day,
    )
    return {
        "groups": groups,
        "pg": pg,
        "sources": [(str(r["id"]), r["title"]) for r in day_sources],
    }


def search(db: DB, text: str, page: int) -> dict:
    """Items whose title or text holds every word typed, newest first. With the index a word may
    be only begun, and items holding the words whole come first, or "AI" would drown in "aid"."""
    words = WORD.findall(unicodedata.normalize("NFC", text))[:12]
    if not words:
        return {"items": [], "pg": pages.pager(1, PER_PAGE, 0), "how": ""}
    if has_fts(db):
        cond = "i.id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)"
        args = [" ".join(f'"{w}"*' for w in words)]
        order, whole = f"{cond} DESC, ", [" ".join(f'"{w}"' for w in words)]
    else:
        cond = " AND ".join("(i.title LIKE ? OR i.text LIKE ?)" for _ in words)
        args = [x for w in words for x in (f"%{w}%", f"%{w}%")]
        order, whole = "", []
    total = db.one(f"SELECT COUNT(*) AS n FROM items i WHERE {cond}", *args)["n"]  # nosec B608
    pg = pages.pager(page, PER_PAGE, total)
    rows = db.all(
        f"{letter.ITEM_SQL} WHERE {cond} ORDER BY {order}"  # nosec B608
        " COALESCE(i.published, i.fetched) DESC, i.id DESC LIMIT ? OFFSET ?",
        *args,
        *whole,
        PER_PAGE,
        pg.offset,
    )
    return {"items": [letter._item(r) for r in rows], "pg": pg}  # pylint: disable=protected-access


# a day row with no items is no edition (a build before any source existed left it)
HAS_ITEMS = "EXISTS (SELECT 1 FROM items i WHERE i.day = d.day)"


def edition(db: DB, day: str = "") -> Any:
    """The edition of ``day``, as its mail's button asks; the newest for no day or an unknown one."""
    asked = db.one("SELECT * FROM days WHERE day = ?", day) if day else None
    return asked or db.one(
        f"SELECT * FROM days d WHERE {HAS_ITEMS} ORDER BY day DESC LIMIT 1"  # nosec B608
    )


def recent(db: DB, since: str) -> list[dict]:
    """The editions from the day ``since`` on, newest first, each with its lead's title, the mail
    kept of it and a version that changes when the edition or a vote in it does."""
    rows = db.all(
        "SELECT d.day, d.mail_edition AS mail, d.built_at || ' ' || d.mail_state"
        " || ' ' || coalesce(d.mail_edition, 0)"
        " || ' ' || (SELECT SUM(version) FROM items WHERE day = d.day) AS version,"
        " (SELECT title FROM items WHERE day = d.day AND pick = 1"
        " ORDER BY lead DESC, rank DESC, id LIMIT 1) AS lead"
        f" FROM days d WHERE d.day >= ? AND {HAS_ITEMS} ORDER BY d.day DESC",  # nosec B608
        since,
    )
    return [{**dict(r), "title": pages.day(r["day"])} for r in rows]


def _is_day(word: str, day: str, mail_state: str) -> bool:
    """Whether a typed word fits this day. One or two digits are the day of the month, or the 2
    of "2 Jan" would be found in every date of 2026."""
    d = date.fromisoformat(day)
    if word.isdecimal() and len(word) < 3:
        return int(word) == d.day
    return ("-" in word and word in day) or find.matches(
        word, f"{d:%A %B %Y}", mail_state or "not mailed"
    )


def days(db: DB, page: int, q: str = "") -> dict:
    # one row a day, and SQLite cannot name a month: matched here, before the page is cut
    rows = [
        r
        for r in db.all(f"SELECT * FROM days d WHERE {HAS_ITEMS} ORDER BY day DESC")  # nosec B608
        if all(_is_day(word, r["day"], r["mail_state"]) for word in q.split())
    ]
    pg = pages.pager(page, PER_PAGE, len(rows))
    shown = rows[pg.offset : pg.offset + PER_PAGE]
    return {"days": [{**dict(r), "counts": letter.counts(r)} for r in shown], "pg": pg, "q": q}


def sources(db: DB, q: Any) -> list[dict]:
    where, args = [], []
    if q.get("section", "") in SLUGS:
        where.append("s.section = ?")
        args.append(q["section"])
    if q.get("enabled") in ("on", "off"):
        where.append("s.enabled = ?")
        args.append(int(q["enabled"] == "on"))
    if q.get("failing"):
        where.append("s.fail_count > 0")
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    rows = db.all(
        "SELECT s.*, (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id"
        "  AND i.fetched >= datetime('now', '-7 days')) AS week,"
        " (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id"
        "  AND i.fetched >= datetime('now', '-1 day')) AS today"
        f" FROM sources s{cond} ORDER BY s.title COLLATE NOCASE, s.id",  # nosec B608
        *args,
    )
    return [
        {**dict(r), "shown": shown(r["url"]), "section_label": LABELS.get(r["section"], "")}
        for r in rows
    ]


# the owner's texts as Profile shows them: (label, what it is for)
TEXTS = {
    "profile": (
        "Profile",
        "Who you are and what you need to know, in your own words. The ranking model reads it"
        " every morning.",
    ),
    "kit": (
        "Kit",
        "One product or version per line: what you run. An item about one of these goes under"
        " Affects your kit.",
    ),
    "customer": (
        "Customer technology",
        "One technology per line that your customers run. Changes to these go under For your"
        " customers.",
    ),
}


def score(value: float) -> str:
    """A learned score as it is shown, with its sign."""
    return f"{value:+g}" if value else "0"


def learned(db: DB) -> dict:
    ranked = db.all("SELECT id, title, score FROM sources ORDER BY score DESC, title")
    topics = store.topic_scores(db)
    votes = db.all(
        "SELECT i.id, i.title, i.url, i.day, i.vote, i.voted_at, s.title AS source_title"
        " FROM items i JOIN sources s ON s.id = i.source_id WHERE i.vote IS NOT NULL"
        " ORDER BY i.voted_at DESC LIMIT 50"
    )
    return {
        "top": ranked[:15],
        "bottom": list(reversed(ranked[-15:])) if len(ranked) > 15 else [],
        "topics": sorted(
            ((LABELS[s], topics.get(s, 0.0)) for s in SLUGS), key=lambda t: (-t[1], t[0])
        ),
        "votes": votes,
    }
