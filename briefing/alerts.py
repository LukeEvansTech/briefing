"""A story worth an alert before the morning's mail. The sort model's ``urgent`` tag chooses it
(kit the owner runs, with a flaw exploited or rated critical); the rules here only hold back:

- at most ``BRIEFING_STORY_ALERTS`` in any 24 hours, 1 unless set, and 0 turns them off
- none for a kit entry or a story that an alert or an edition told of in the last ``REST`` days:
  each outlet's report has its own story key, so the kit entry is what stops a repeat. One
  exception, once per story: an edition carried it, and a later report under the same story key
  is the first to say the flaw is being exploited (``AGAIN``)
- only between ``WAKING`` hours, and never late: a story of the night is in the morning's mail
- only a story stored in the last ``FRESH`` hours whose feed dates it in the last day

Each is written down before it is sent, so a crash or a failed send never repeats it.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any
from zoneinfo import ZoneInfo

from fieldkit import notify, runs
from fieldkit.db import DB

from . import db as store
from . import sources
from .config import Settings

log = logging.getLogger(__name__)
REST = 7  # days
WAKING = range(7, 22)  # local hours
FRESH = 12  # hours

# The report ``i`` is the first to call a story that an edition carried exploited. A row from before
# ``exploited`` was stored counts as exploited if it was urgent, and so does an old alert, so an
# update to this version repeats nothing.
AGAIN = (
    "(i.exploited IS 1"  # never NULL: it stands under a NOT
    " AND EXISTS (SELECT 1 FROM items o WHERE o.story = i.story AND o.day IS NOT NULL)"
    " AND NOT EXISTS (SELECT 1 FROM items o WHERE o.story = i.story AND o.day IS NOT NULL"
    "  AND COALESCE(o.exploited, o.urgent) = 1)"
    " AND NOT EXISTS (SELECT 1 FROM story_alerts a WHERE a.story = i.story"
    "  AND COALESCE(a.exploited, 1) = 1))"
)


def _next(db: DB, now: dt.datetime, today: dt.date, most: int) -> Any:
    """Write down the story to tell now and return it, or None. The newest first."""

    def ago(**span: int) -> str:
        return (now - dt.timedelta(**span)).strftime(runs.FORMAT)

    with store.write(db) as c:
        told = c.execute("SELECT COUNT(*) FROM story_alerts WHERE at > ?", (ago(days=1),))
        if told.fetchone()[0] >= most:
            return None
        row = c.execute(
            "SELECT i.id, i.title, i.kit, i.story, i.exploited, s.title AS source FROM items i"
            " JOIN sources s ON s.id = i.source_id"
            " WHERE i.urgent = 1 AND i.kit IS NOT NULL AND i.day IS NULL"
            " AND i.fetched > ? AND i.published BETWEEN ? AND ?"
            " AND NOT EXISTS (SELECT 1 FROM story_alerts a WHERE a.at > ?"
            "  AND (a.kit = i.kit OR a.story = i.story)"
            f"  AND NOT (a.story IS i.story AND {AGAIN}))"
            " AND NOT EXISTS (SELECT 1 FROM items o WHERE o.day > ?"
            "  AND (o.story = i.story OR (o.urgent = 1 AND o.kit = i.kit))"
            f"  AND NOT (o.story IS i.story AND {AGAIN}))"
            " ORDER BY i.published DESC, i.id DESC LIMIT 1",  # nosec B608: AGAIN is fixed text
            (
                ago(hours=FRESH),
                ago(days=1),
                ago(hours=-1),  # a clock may be off; a feed that dates an entry ahead is not news
                ago(days=REST),
                (today - dt.timedelta(days=REST)).isoformat(),
            ),
        ).fetchone()
        if row is not None:
            c.execute(
                "INSERT INTO story_alerts (at, kit, story, exploited) VALUES (?, ?, ?, ?)",
                (now.strftime(runs.FORMAT), row["kit"], row["story"], row["exploited"] or 0),
            )
        return row


def run(db: DB, s: Settings, now: dt.datetime | None = None) -> int:
    """Tell what is due after a fetch; how many alerts were sent."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not (s.common.apprise_urls or (s.common.push_on and notify.phones(db)["count"])):
        return 0  # nobody to tell, so the day's alert is not used up
    local = now.astimezone(ZoneInfo(s.common.timezone))
    if local.hour not in WAKING:
        return 0
    sent = 0
    while (row := _next(db, now, local.date(), s.story_alerts)) is not None:
        path = f"items/{row['id']}"
        facts = [sources.spoken(row["source"])]
        # an entry with no title is stored under its address, which may hold a key
        bare = row["title"].startswith(("http://", "https://"))
        what = "A new report" if bare else row["title"]
        title, body, button = notify.compose(row["kit"], what, facts, "story")
        said = notify.send(
            s.common.apprise_urls,
            title,
            body,
            s.common.link(f"/{path}"),
            button,
            db=db,
            common=s.common,
            open=path,
        )
        log.info("story %s alerted: %s", row["id"], said.partition(":")[0])
        # ``took``: a phone has it, though another channel refused it
        if getattr(said, "took", said == "sent"):
            sent += 1
            db.run(
                "UPDATE items SET alerted = ? WHERE id = ?", now.strftime(runs.FORMAT), row["id"]
            )
    return sent
