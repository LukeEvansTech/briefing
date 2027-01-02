"""The app's schema and the small reads and writes many modules share.

Times are UTC in ``runs.FORMAT`` (``2026-01-02 07:00:00``), so they sort as text and the shared
page helpers read them. Items are kept for good. The copies of their articles (``copies.py``)
sit in tables of their own and go after ``copies.DAYS`` unless saved. Two run ledgers live beside the tables, one per job, each with its
own lock: fetches (``fetch_runs``) and editions (``edition_runs``).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fieldkit import archive, bookmarks, editions, llm_cache, retention, runs
from fieldkit.db import DB, add_column

FETCH = runs.Ledger(prefix="fetch_")
EDITION = runs.Ledger(prefix="edition_")
FETCH_LOCK, EDITION_LOCK = "fetch", "edition"
SCORE_CAP = 20.0  # a learned score stays within plus or minus this
TEXTS = ("profile", "kit", "customer")  # the owner's own text, each saved with a version

LIBRARY = (
    FETCH.schema
    + EDITION.schema
    + llm_cache.SCHEMA
    + editions.SCHEMA
    + bookmarks.SCHEMA
    + retention.SCHEMA
    + archive.SCHEMA
)
SCHEMA = LIBRARY + """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused, so an old form cannot match a new row
    kind TEXT NOT NULL CHECK (kind IN ('rss', 'reddit')),
    title TEXT NOT NULL,
    url TEXT NOT NULL,              -- for reddit: r/<name>
    section TEXT NOT NULL DEFAULT 'other',  -- a hint to the sorting model
    enabled INTEGER NOT NULL DEFAULT 1,
    limit_n INTEGER NOT NULL DEFAULT 5,     -- reddit: the top N of the day
    score REAL NOT NULL DEFAULT 0,          -- learned from votes
    etag TEXT,
    modified TEXT,
    last_ok TEXT,
    last_error TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    capped TEXT,                    -- the last read that stored fewer than it carried, and why
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE (kind, url)
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused, so an old form cannot match a new row
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',  -- the feed's summary, plain text, capped
    author TEXT NOT NULL DEFAULT '',
    published TEXT,
    fetched TEXT NOT NULL,
    section TEXT,
    sorted_at TEXT,
    story TEXT,                     -- shared by items about the same event
    kit TEXT,
    customer TEXT,
    urgent INTEGER NOT NULL DEFAULT 0,
    day TEXT,                       -- the edition it belongs to, YYYY-MM-DD
    rank REAL,
    pick INTEGER NOT NULL DEFAULT 0,
    lead INTEGER NOT NULL DEFAULT 0,
    why TEXT,
    summary TEXT,
    summary_from TEXT,
    image BLOB,                     -- a pick's picture as a small JPEG, sent inside the mail
    vote TEXT,                      -- the verdict: good, bad or NULL (fieldkit.verdict)
    reasons TEXT NOT NULL DEFAULT '',  -- why a Bad, comma-separated from votes.REASONS
    voted_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE (source_id, guid)
);
CREATE INDEX IF NOT EXISTS items_day ON items (day, section);
CREATE INDEX IF NOT EXISTS items_section ON items (section);
CREATE INDEX IF NOT EXISTS items_published ON items (published);
CREATE INDEX IF NOT EXISTS items_fetched ON items (fetched);
CREATE INDEX IF NOT EXISTS items_story ON items (story);
CREATE INDEX IF NOT EXISTS items_voted ON items (voted_at);
CREATE TABLE IF NOT EXISTS article_copies (  -- a copy of what an item links to (copies.py)
    item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    fetched TEXT NOT NULL,          -- when the copy was made: its age
    tried TEXT NOT NULL,            -- when a part of it was last tried
    url TEXT NOT NULL,              -- the article a Reddit post only links to, or ''
    missing TEXT NOT NULL,          -- why it is not the article, or ''
    retry INTEGER NOT NULL,         -- reading it again may work
    chars INTEGER NOT NULL,         -- how much text the model is given
    blocks TEXT NOT NULL,           -- JSON (reader.py)
    brief TEXT                      -- JSON: points, matters, know
);
CREATE TABLE IF NOT EXISTS article_pictures (
    item_id INTEGER NOT NULL REFERENCES article_copies(item_id) ON DELETE CASCADE,
    name TEXT NOT NULL,             -- from the bytes, so its address changes when they do
    jpeg BLOB NOT NULL,
    PRIMARY KEY (item_id, name)
);
CREATE TABLE IF NOT EXISTS days (
    day TEXT PRIMARY KEY,
    built_at TEXT NOT NULL,
    mailed_at TEXT,
    mail_state TEXT NOT NULL DEFAULT '',
    counts TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS story_alerts (  -- each one tried (alerts.py): kept when its item is deleted
    at TEXT NOT NULL,
    kit TEXT NOT NULL,
    story TEXT
);
"""

FTS = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title, text, content='items', content_rowid='id'
)""",
    """CREATE TRIGGER IF NOT EXISTS items_fts_add AFTER INSERT ON items BEGIN
  INSERT INTO items_fts (rowid, title, text) VALUES (new.id, new.title, new.text);
END""",
    """CREATE TRIGGER IF NOT EXISTS items_fts_del AFTER DELETE ON items BEGIN
  INSERT INTO items_fts (items_fts, rowid, title, text) VALUES ('delete', old.id, old.title, old.text);
END""",
    """CREATE TRIGGER IF NOT EXISTS items_fts_upd AFTER UPDATE OF title, text ON items BEGIN
  INSERT INTO items_fts (items_fts, rowid, title, text) VALUES ('delete', old.id, old.title, old.text);
  INSERT INTO items_fts (rowid, title, text) VALUES (new.id, new.title, new.text);
END""",
)
FTS_FILL = "INSERT INTO items_fts (items_fts) VALUES ('rebuild')"
# Written in the transaction that fills the index. The table alone does not say it was filled: an
# older version could stop between making the two.
FTS_FILLED = "search_index_filled"
HAS_FTS = (
    "SELECT 1 FROM sqlite_master WHERE name = 'items_fts'"
    f" AND EXISTS (SELECT 1 FROM kv WHERE key = '{FTS_FILLED}')"
)


def migrate(c: sqlite3.Connection) -> None:
    """Columns added after the first release go here, one ``add_column`` each."""
    add_column(c, "days", "mail_edition", "INTEGER")
    add_column(c, "items", "image", "BLOB")
    add_column(c, "items", "picture", "TEXT NOT NULL DEFAULT ''")  # its address; image is the bytes
    add_column(c, "items", "alerted", "TEXT")  # when an alert of it was sent (alerts.py)
    add_column(c, "items", "reasons", "TEXT NOT NULL DEFAULT ''")
    # whether the report says the flaw is being exploited (alerts.py); NULL from before it was asked
    add_column(c, "items", "exploited", "INTEGER")
    add_column(c, "story_alerts", "exploited", "INTEGER")
    add_column(c, "story_alerts", "cves", "TEXT")  # the numbers its item named, space-separated
    # a rebuild once kept the time an earlier build was mailed; that build is gone
    c.execute("UPDATE days SET mailed_at = NULL WHERE mailed_at < built_at")
    # "off topic" was renamed on the day it shipped; a vote given that day keeps its reason
    c.execute(
        "UPDATE items SET reasons = replace(reasons, 'off topic', 'not interested')"
        " WHERE reasons LIKE '%off topic%'"
    )
    # the archive's queue was this app's own table in 0.28
    if c.execute("SELECT 1 FROM sqlite_master WHERE name = 'archive_sends'").fetchone():
        if not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
        c.execute(
            "INSERT OR IGNORE INTO fk_archive (key, queued, sent, archive_id, refused, tries)"
            " SELECT item_id, queued, sent, archive_id, refused, tries FROM archive_sends"
        )
        c.execute("DROP TABLE archive_sends")
    for name in TEXTS:
        c.execute(
            "INSERT OR IGNORE INTO kv (key, value) VALUES (?, ?)",
            (name, json.dumps({"text": "", "version": 1})),
        )
    # a vote was 1, -1 or 0 and is the verdict's word now, NULL for none: one transaction
    kind = c.execute("SELECT type FROM pragma_table_info('items') WHERE name = 'vote'").fetchone()
    if kind[0].upper() == "INTEGER":
        if not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
        c.execute("ALTER TABLE items ADD COLUMN verdict TEXT")
        c.execute("UPDATE items SET verdict = CASE vote WHEN 1 THEN 'good' WHEN -1 THEN 'bad' END")
        c.execute("ALTER TABLE items DROP COLUMN vote")
        c.execute("ALTER TABLE items RENAME COLUMN verdict TO vote")


@contextmanager
def write(db: DB) -> Iterator[sqlite3.Connection]:
    """``db.tx()`` that takes the write lock first: SQLite would otherwise begin only at the
    first write, so a read the writes depend on could be overtaken by another writer."""
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        yield c


def has_fts(db: DB) -> bool:
    """Whether the search index is there and holds every item."""
    return db.one(HAS_FTS) is not None


def open_db(path: Path) -> DB:
    db = DB(path, SCHEMA, migrate)
    try:
        with write(db) as c:  # one transaction, so an interrupted start leaves no part of it
            filled = c.execute(HAS_FTS).fetchone()
            for statement in FTS:
                c.execute(statement)
            if not filled:
                c.execute(FTS_FILL)
                c.execute(
                    "INSERT OR REPLACE INTO kv (key, value) VALUES (?, 'true')", (FTS_FILLED,)
                )
    except sqlite3.OperationalError as e:
        if "no such module" not in str(e):
            raise
        # an SQLite without FTS5: search falls back to LIKE
    return db


def text(db: DB, name: str) -> dict[str, Any]:
    """One of the owner's texts: ``{"text": ..., "version": n}``."""
    found = db.get(name, None)
    return found if isinstance(found, dict) else {"text": "", "version": 1}


def lines(db: DB, name: str) -> list[str]:
    """The kit or customer list: one entry per non-blank line, as written."""
    return [ln.strip() for ln in text(db, name)["text"].splitlines() if ln.strip()]


def save_text(db: DB, name: str, value: str, version: int) -> bool:
    """Write the text only when the stored version is the one the form showed; False when
    another save came first (nothing is written then)."""
    if name not in TEXTS:
        raise ValueError(name)
    with db.tx() as c:
        cur = c.execute(
            "UPDATE kv SET value = json_object('text', ?, 'version', ?)"
            " WHERE key = ? AND json_extract(value, '$.version') = ?",
            (value, version + 1, name, version),
        )
        return cur.rowcount == 1


def clamp(score: float) -> float:
    return max(-SCORE_CAP, min(SCORE_CAP, score))


def topic_scores(db: DB) -> dict[str, float]:
    found = db.get("topic_scores", {})
    return found if isinstance(found, dict) else {}
