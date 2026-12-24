"""Adding, changing and removing sources, and the seed file.

Every change is one conditional write carrying the version the form showed: a form that is
out of date changes nothing. Only fields that differ from what is stored are written.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from fieldkit import bookmarks
from fieldkit.db import DB

from . import db as store
from . import feeds, reddit, votes
from .config import SLUGS
from .feeds import FeedError

KINDS = ("rss", "reddit")
TITLE_MAX = 200


def shown(url: str) -> str:
    """A source's address as pages show it: scheme, host and path. A user, password or query
    string (where a private feed keeps its key) is never shown."""
    if url.startswith("r/"):
        return url
    try:  # a malformed address or a port that is not a number: show nothing, never fail
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
    except ValueError:
        return ""
    return f"{p.scheme}://{host}{port}{p.path}" if host else ""


def spoken(title: str) -> str:
    """A source's title for an alert. One added without a title is named after its address, which
    may hold a key: only the host is said."""
    if "://" not in title:
        return title
    try:
        return urllib.parse.urlsplit(title).hostname or "A feed"
    except ValueError:
        return "A feed"


def signed_in(url: str) -> bool:
    """Whether an address carries a user or password part."""
    try:
        return "@" in urllib.parse.urlsplit(url.strip()).netloc
    except ValueError:  # malformed: clean() refuses it as not an address
        return False


def clean(kind: str, title: str, url: str, section: str, limit: int) -> dict[str, Any]:
    """A source's fields, checked; raises ValueError with a sentence to show."""
    if kind not in KINDS:
        raise ValueError("Kind must be a feed or Reddit.")
    title = feeds.squash(title)[:TITLE_MAX]
    url = url.strip()
    if kind == "rss":
        if signed_in(url):
            raise ValueError("Feeds that need a sign-in are not supported.")
        if not feeds.web_link(url) or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("A feed's address starts with https:// or http://.")
        if not shown(url):
            raise ValueError("A feed's address needs a host and, if any, a port number.")
    else:
        try:
            url = f"r/{reddit.subreddit(url)}"
        except FeedError as e:
            raise ValueError(f"{e}.") from None
    if section not in SLUGS:
        raise ValueError("Section is not one of the choices.")
    if not 1 <= limit <= 100:
        raise ValueError("Limit must be a whole number from 1 to 100.")
    return {
        "kind": kind,
        "title": title or shown(url),
        "url": url,
        "section": section,
        "limit_n": limit,
    }


def add(db: DB, fields: dict[str, Any], check: Callable[[dict], Any] | None = None) -> int:
    """Add a source after ``check`` read it once (it raises when the source cannot be read).
    Raises ValueError for a source already listed."""
    if db.one("SELECT 1 FROM sources WHERE kind = ? AND url = ?", fields["kind"], fields["url"]):
        raise ValueError("That source is already listed.")
    if check is not None:
        check(fields)
    try:  # the unique address decides: another add may have landed while this one was read
        return db.run(
            "INSERT INTO sources (kind, title, url, section, limit_n) VALUES (?, ?, ?, ?, ?)",
            fields["kind"],
            fields["title"],
            fields["url"],
            fields["section"],
            fields["limit_n"],
        )
    except sqlite3.IntegrityError:
        raise ValueError("That source is already listed.") from None


def change(db: DB, source_id: int, version: int, wanted: dict[str, Any]) -> str:
    """Write the fields of ``wanted`` that differ from what is stored, when the stored version
    is the form's: ``"saved"``, ``"unchanged"``, ``"stale"`` or ``"missing"``."""
    allowed = {"enabled", "section", "limit_n", "title"}
    with store.write(db) as c:
        row = c.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            return "missing"
        if row["version"] != version:
            return "stale"
        diff = {k: v for k, v in wanted.items() if k in allowed and row[k] != v}
        if not diff:
            return "unchanged"
        sets = ", ".join(f"{k} = ?" for k in diff)  # names from the allowed set, never input
        cur = c.execute(
            f"UPDATE sources SET {sets}, version = version + 1 WHERE id = ? AND version = ?",  # nosec B608
            (*diff.values(), source_id, version),
        )
        return "saved" if cur.rowcount == 1 else "stale"


def delete(db: DB, source_id: int, version: int) -> str:
    """Remove a source and, with it, its items and their votes; the sections those votes
    counted in are scored again in the same transaction. ``"kept"`` when one of them is saved:
    a saved article stays until the owner takes it off the list."""
    with store.write(db) as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM items WHERE source_id = ?", (source_id,))]
        if bookmarks.saved(c, ids):
            return "kept"
        voted = c.execute(
            "SELECT DISTINCT section FROM items WHERE source_id = ? AND vote IS NOT NULL"
            " AND section IS NOT NULL",
            (source_id,),
        ).fetchall()
        cur = c.execute("DELETE FROM sources WHERE id = ? AND version = ?", (source_id, version))
        if cur.rowcount == 1:
            for row in voted:
                votes.relearn_topic(c, row["section"])
            return "deleted"
        found = c.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
        return "stale" if found else "missing"


def seed(db: DB, path: Path, replace: bool = False, dry_run: bool = False) -> list[str]:
    """Import a seed file; safe to run twice. Sources are matched by kind and address: one
    already listed keeps its enabled flag and score (its title and section follow the file).
    The profile, kit and customer texts are written only while empty, unless ``replace``."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("a seed file is one JSON object")
    said: list[str] = []
    texts = {
        "profile": data.get("profile"),
        "kit": "\n".join(data["kit"]) if isinstance(data.get("kit"), list) else None,
        "customer": "\n".join(data["customer"]) if isinstance(data.get("customer"), list) else None,
    }
    for name, value in texts.items():
        if not isinstance(value, str):
            continue
        now = store.text(db, name)
        if now["text"].strip() and not replace:
            said.append(f"{name}: kept (already written)")
            continue
        if not dry_run:
            store.save_text(db, name, value.strip(), now["version"])
        said.append(f"{name}: written")
    for raw in data.get("sources") or []:
        try:
            f = clean(
                str(raw.get("kind", "rss")),
                str(raw.get("title", "")),
                str(raw.get("url", "")),
                str(raw.get("section", "other")),
                int(raw.get("limit", 5)),
            )
        except (ValueError, TypeError, AttributeError) as e:
            said.append(f"skipped {str(raw)[:60]!r}: {e}")
            continue
        row = db.one("SELECT * FROM sources WHERE kind = ? AND url = ?", f["kind"], f["url"])
        if row is not None:
            wanted = {k: f[k] for k in ("title", "section", "limit_n")}
            got = "unchanged" if dry_run else change(db, row["id"], row["version"], wanted)
            said.append(f"{f['title']}: {'updated' if got == 'saved' else 'unchanged'}")
            continue
        if not dry_run:
            db.run(
                "INSERT INTO sources (kind, title, url, section, limit_n, enabled)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (kind, url) DO NOTHING",
                f["kind"],
                f["title"],
                f["url"],
                f["section"],
                f["limit_n"],
                int(raw.get("enabled", True) is not False),
            )
        said.append(f"{f['title']}: added")
    return said
