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


def toggled(current: int, pressed: int) -> int:
    """Pressing the vote already given clears it; pressing the other one replaces it."""
    return 0 if current == pressed else pressed


def vote(db: DB, item_id: int, pressed: int, version: int) -> str:
    """Apply one press; ``"saved"``, ``"stale"`` (the page was out of date: nothing written) or
    ``"missing"``."""
    if pressed not in (1, -1):
        raise ValueError("a vote is 1 or -1")
    with write(db) as c:
        row = c.execute(
            "SELECT vote, source_id, section FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            return "missing"
        new = toggled(row["vote"], pressed)
        cur = c.execute(
            "UPDATE items SET vote = ?, voted_at = ?, version = version + 1"
            " WHERE id = ? AND version = ?",
            (new, now() if new else None, item_id, version),
        )
        if cur.rowcount != 1:
            return "stale"
        relearn(c, row["source_id"], row["section"])
    return "saved"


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
