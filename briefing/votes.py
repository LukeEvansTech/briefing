"""Votes, and what they teach: each source's score and each section's topic score.

A vote is the item's verdict, Good or Bad (NULL for none), written by ``fieldkit.verdict.put``.
A score is the sum of the votes on that source's (or section's) items, Good one and Bad minus
one, kept within plus or minus 20, worked out again inside the vote's own transaction. So a
vote adds or takes one, and changing or clearing a vote undoes its earlier effect exactly,
whatever order votes come in. A Bad's reasons are written in that transaction too.
"""

from __future__ import annotations

import json
from typing import Any

from fieldkit import verdict
from fieldkit.db import DB

from .db import clamp

# Why a story was not wanted. The page offers these under Bad; the ranking model sees them.
REASONS = ("not interested", "old news", "thin", "clickbait", "repeat", "other")
NUMBER = {"good": 1, "bad": -1}  # what a vote adds to a score, and what the phone is sent
SUM = "COALESCE(SUM(CASE vote WHEN 'good' THEN 1 WHEN 'bad' THEN -1 ELSE 0 END), 0)"


def toggled(current: str, pressed: str) -> str:
    """Pressing the vote already given clears it; pressing the other one replaces it."""
    return "" if current == pressed else pressed


def pressed_reason(vote_now: str, reasons_now: str, reason: str) -> tuple[str, str]:
    """A Bad with a reason toggles that reason; taking the last one off clears the vote."""
    had = [r for r in reasons_now.split(",") if r] if vote_now == "bad" else []
    kept = [r for r in had if r != reason] if reason in had else [*had, reason]
    return ("bad" if kept else ""), ",".join(kept)


def _put(
    db: DB, item_id: int, rating: str, seen: int, reasons: str | None, at: str | None = None
) -> tuple[str, int] | None:
    """``verdict.put`` on this app's columns. ``reasons`` (None: keep them) and both scores
    change in its transaction; a change of reasons alone moves the version too."""

    def also(c: Any, was: str, now: str) -> bool:
        row = c.execute(
            "SELECT source_id, section, reasons FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        changed = reasons is not None and row["reasons"] != reasons
        if changed:
            c.execute("UPDATE items SET reasons = ? WHERE id = ?", (reasons, item_id))
        if was != now:
            relearn(c, row["source_id"], row["section"])
        if not now:  # no vote has no vote time
            c.execute("UPDATE items SET voted_at = NULL WHERE id = ?", (item_id,))
        return changed

    return verdict.put(
        db, "items", item_id, rating, seen, version="version", when="voted_at", at=at, also=also
    )


def vote(db: DB, item_id: int, pressed: str, version: int, reason: str = "") -> str:
    """Apply one press of ``good`` or ``bad``; ``"saved"``, ``"stale"`` (the page was out of
    date: nothing written) or ``"missing"``."""
    if pressed not in NUMBER:
        raise ValueError("a vote is good or bad")
    if reason and (pressed != "bad" or reason not in REASONS):
        raise ValueError("a reason goes with Bad and comes from REASONS")
    row = db.one("SELECT vote, reasons, version FROM items WHERE id = ?", item_id)
    if row is None:
        return "missing"
    if row["version"] != version:  # what the press means is read from the version it was made on
        return "stale"
    if reason:
        new, why = pressed_reason(row["vote"] or "", row["reasons"], reason)
    else:
        new, why = toggled(row["vote"] or "", pressed), ""
    try:
        return "saved" if _put(db, item_id, new, version, why) else "missing"
    except verdict.Stale:
        return "stale"


def set_vote(db: DB, item_id: int, wanted: str) -> tuple[str, dict[str, str]]:
    """Make an item's vote ``wanted`` (good or bad), for a link pressed in the mail: it sets,
    never toggles, so the same link pressed again changes nothing. A Bad that is already there
    keeps its reasons. ``"saved"``, ``"missing"`` or ``"stale"``, and what ``restore`` needs
    to undo this press: the vote, reasons and vote time it replaced and the version it left."""
    for _ in range(3):  # a press on the page at the same moment costs one more read
        row = db.one("SELECT vote, reasons, voted_at, version FROM items WHERE id = ?", item_id)
        if row is None:
            return "missing", {}
        was = {"was": row["vote"] or "", "reasons": row["reasons"], "at": row["voted_at"] or ""}
        try:
            done = _put(db, item_id, wanted, row["version"], None if wanted == "bad" else "")
        except verdict.Stale:
            continue
        if done is None:
            return "missing", {}
        return "saved", {**was, "version": str(done[1])}
    return "stale", {}


def want(db: DB, item_id: int, wanted: str, reasons: list[str], version: int) -> str:
    """Make an item's vote ``wanted`` ("" for none) with these reasons, for a phone that may send
    it late or twice: it sets, never toggles, and one already so is ``"saved"`` whatever the
    version. Otherwise ``"stale"`` when it changed since ``version``, or ``"missing"``."""
    if wanted not in ("", *NUMBER) or any(r not in REASONS for r in reasons):
        raise ValueError("not a vote this app knows")
    if reasons and wanted != "bad":
        raise ValueError("a reason goes with Bad")
    row = db.one("SELECT vote, reasons FROM items WHERE id = ?", item_id)
    if row is None:
        return "missing"
    had = {r for r in row["reasons"].split(",") if r}
    if (row["vote"] or "") == wanted and had == set(reasons):
        return "saved"
    try:
        why = ",".join(dict.fromkeys(reasons))
        return "saved" if _put(db, item_id, wanted, version, why) else "missing"
    except verdict.Stale:
        return "stale"


def restore(db: DB, item_id: int, was: str, reasons: str, at: str, version: int) -> str:
    """Undo a press from the mail: put back the vote, reasons and vote time it replaced, only
    while the item is still at the version that press left. ``"saved"``, ``"stale"`` or
    ``"missing"``; a press that changed nothing is undone by changing nothing."""
    kept = [r for r in reasons.split(",") if r]
    if was not in ("", *NUMBER) or any(r not in REASONS for r in kept) or (kept and was != "bad"):
        raise ValueError("not a vote this app stored")
    try:
        done = _put(db, item_id, was, version, ",".join(kept), at=at or None)
    except verdict.Stale:
        return "stale"
    return "saved" if done else "missing"


def relearn(c: Any, source_id: int, section: str | None) -> None:
    """Work out one source's score and one section's topic score again from the votes."""
    total = c.execute(
        f"SELECT {SUM} FROM items WHERE source_id = ?", (source_id,)  # nosec B608
    ).fetchone()[0]
    c.execute("UPDATE sources SET score = ? WHERE id = ?", (clamp(float(total)), source_id))
    if section:
        relearn_topic(c, section)


def relearn_topic(c: Any, section: str) -> None:
    """Work out one section's topic score again from the votes."""
    topic = c.execute(
        f"SELECT {SUM} FROM items WHERE section = ?", (section,)  # nosec B608
    ).fetchone()[0]
    row = c.execute("SELECT value FROM kv WHERE key = 'topic_scores'").fetchone()
    scores = json.loads(row["value"]) if row else {}
    scores[section] = clamp(float(topic))
    c.execute(
        "INSERT INTO kv (key, value) VALUES ('topic_scores', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (json.dumps(scores),),
    )
