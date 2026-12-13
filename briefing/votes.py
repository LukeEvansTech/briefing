"""Votes, and what they teach: each source's score and each section's topic score.

A score is the sum of the votes on that source's (or section's) items, kept within plus or
minus 20, worked out again inside the vote's own transaction. So a vote adds or takes one, and
changing or clearing a vote undoes its earlier effect exactly, whatever order votes come in.
"""

from __future__ import annotations

import json
from typing import Any

from fieldkit.db import DB
from fieldkit.runs import now

from .db import clamp, write

# Why a story was not wanted. The page offers these under Thumbs down; the ranking model sees them.
REASONS = ("not interested", "old news", "thin", "clickbait", "repeat", "other")


def toggled(current: int, pressed: int) -> int:
    """Pressing the vote already given clears it; pressing the other one replaces it."""
    return 0 if current == pressed else pressed


def pressed_reason(vote_now: int, reasons_now: str, reason: str) -> tuple[int, str]:
    """A thumbs down with a reason toggles that reason; taking the last one off clears the vote."""
    had = [r for r in reasons_now.split(",") if r] if vote_now == -1 else []
    kept = [r for r in had if r != reason] if reason in had else [*had, reason]
    return (-1 if kept else 0), ",".join(kept)


def vote(db: DB, item_id: int, pressed: int, version: int, reason: str = "") -> str:
    """Apply one press; ``"saved"``, ``"stale"`` (the page was out of date: nothing written) or
    ``"missing"``."""
    if pressed not in (1, -1):
        raise ValueError("a vote is 1 or -1")
    if reason and (pressed != -1 or reason not in REASONS):
        raise ValueError("a reason goes with a thumbs down and comes from REASONS")
    with write(db) as c:
        row = c.execute(
            "SELECT vote, reasons, source_id, section FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            return "missing"
        if reason:
            new, why = pressed_reason(row["vote"], row["reasons"], reason)
        else:
            new, why = toggled(row["vote"], pressed), ""
        cur = c.execute(
            "UPDATE items SET vote = ?, reasons = ?, voted_at = ?, version = version + 1"
            " WHERE id = ? AND version = ?",
            (new, why, now() if new else None, item_id, version),
        )
        if cur.rowcount != 1:
            return "stale"
        relearn(c, row["source_id"], row["section"])
    return "saved"


def set_vote(db: DB, item_id: int, wanted: int) -> str:
    """Make an item's vote ``wanted`` (1 or -1), for a link pressed in the mail: it
    sets, never toggles, so the same link pressed again changes nothing. A thumbs down that is
    already there keeps its reasons. ``"saved"``, ``"missing"`` or ``"stale"``."""
    for _ in range(3):  # a press on the page at the same moment costs one more read
        row = db.one("SELECT vote, version FROM items WHERE id = ?", item_id)
        if row is None:
            return "missing"
        if row["vote"] == wanted:
            return "saved"
        # it has the other vote or none, so this press sets it
        said = vote(db, item_id, wanted, row["version"])
        if said != "stale":
            return said
    return "stale"


def relearn(c: Any, source_id: int, section: str | None) -> None:
    """Work out one source's score and one section's topic score again from the votes."""
    total = c.execute(
        "SELECT COALESCE(SUM(vote), 0) FROM items WHERE source_id = ?", (source_id,)
    ).fetchone()[0]
    c.execute("UPDATE sources SET score = ? WHERE id = ?", (clamp(float(total)), source_id))
    if section:
        relearn_topic(c, section)


def relearn_topic(c: Any, section: str) -> None:
    """Work out one section's topic score again from the votes."""
    topic = c.execute(
        "SELECT COALESCE(SUM(vote), 0) FROM items WHERE section = ?", (section,)
    ).fetchone()[0]
    row = c.execute("SELECT value FROM kv WHERE key = 'topic_scores'").fetchone()
    scores = json.loads(row["value"]) if row else {}
    scores[section] = clamp(float(topic))
    c.execute(
        "INSERT INTO kv (key, value) VALUES ('topic_scores', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (json.dumps(scores),),
    )
