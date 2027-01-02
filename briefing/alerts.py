"""A story worth an alert before the morning's mail. The sort model's ``urgent`` tag chooses it
(kit the owner runs, with a flaw exploited or rated critical); the rules here only hold back:

- at most ``BRIEFING_STORY_ALERTS`` in any 24 hours, 1 unless set, and 0 turns them off
- none for a kit entry or a story that an alert or an edition told of in the last ``REST`` days:
  each outlet's report has its own story key, so the kit entry is what stops a repeat. One
  exception, once per story: a later report is the first to say that the flaw of a story already
  told is being exploited (``_again``)
- only between ``WAKING`` hours, and never late: a story of the night is in the morning's mail
- only a story stored in the last ``FRESH`` hours whose feed dates it in the last day

Each is written down before it is sent, so a crash or a failed send never repeats it.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import sqlite3
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from fieldkit import notify, runs
from fieldkit.db import DB

from . import db as store
from . import feeds, sources
from .config import Settings

log = logging.getLogger(__name__)
REST = 7  # days
WAKING = range(7, 22)  # local hours
FRESH = 12  # hours

MEMORY = 30  # days: how far back the reports of one story are looked for
ROUND_UP = 3  # an item that names more CVE numbers than this is a list, not one story

_DASH = "\\-\u00ad\u2010-\u2015\u2043\u2212\ufe58\ufe63\uff0d"  # the hyphens a feed may write
# never a number cut short: "CVE-2026-1234..." may be the start of a longer one
CVE = re.compile(
    rf"(?<![a-z0-9])cve[\s{_DASH}]{{1,3}}([0-9]{{4}})\s?[{_DASH}]\s?([0-9]{{4,}})(?![0-9\u2026]|\.\.)",
    re.IGNORECASE,
)


def numbers(title: str, text: str) -> frozenset[str]:
    """The CVE numbers an item names, or none for a round-up: what it lists is not one story."""
    if len(text) >= feeds.TEXT_MAX:
        text += "\u2026"  # cut when it was stored, perhaps inside a number
    found = frozenset(f"{year}-{n}" for year, n in CVE.findall(f"{title}\n{text}"))
    return found if len(found) <= ROUND_UP else frozenset()


class Report(NamedTuple):
    """An item or an alert, as far as it may be about the same story as another."""

    story: str | None
    ours: bool  # of the same kit entry as the report in question
    cves: frozenset[str]  # only when ``ours``
    told: bool  # by an edition or an alert
    exploited: bool
    recent: bool  # told in the last ``REST`` days


def _reports(c: sqlite3.Connection, i: Any, at: str, day: str, since: str) -> list[Report]:
    """The other items and the alerts since ``since``. One from before ``exploited`` was stored
    counts as exploited if it was urgent, and so does an old alert, so an update to this version
    repeats nothing."""
    items = c.execute(
        "SELECT story, kit IS ? AS ours, CASE WHEN kit = ? THEN title ELSE '' END AS title,"
        " CASE WHEN kit = ? THEN text ELSE '' END AS text, day IS NOT NULL AS told,"
        " COALESCE(exploited, urgent) AS exploited, COALESCE(day > ?, 0) AS recent"
        " FROM items WHERE fetched > ? AND id != ? AND (story IS NOT NULL OR kit = ?)",
        (i["kit"], i["kit"], i["kit"], day, since, i["id"], i["kit"]),
    )
    out = [
        Report(
            r["story"],
            bool(r["ours"]),
            numbers(r["title"], r["text"]),
            bool(r["told"]),
            bool(r["exploited"]),
            bool(r["recent"]),
        )
        for r in items
    ]
    for a in c.execute("SELECT * FROM story_alerts WHERE at > ?", (since,)):
        ours = a["kit"] == i["kit"]
        cves = frozenset((a["cves"] or "").split()) if ours else frozenset()
        out.append(Report(a["story"], ours, cves, True, a["exploited"] != 0, a["at"] > at))
    return out


def _again(i: Any, reports: list[Report]) -> bool:
    """Whether ``i`` is the first report to say that the flaw of a story already told is being
    exploited. Reports are one story when they share the story key, or the kit entry and a CVE
    number, directly or through another report."""
    keys, cves = {i["story"]} - {None}, set(numbers(i["title"], i["text"]))
    linked: list[Report] = []
    rest = reports
    while True:
        near: list[Report] = []
        far: list[Report] = []
        for r in rest:
            (near if r.story in keys or r.cves & cves else far).append(r)
        if not near:
            break
        linked, rest = linked + near, far
        for r in near:
            keys |= {r.story} - {None}
            cves |= r.cves
    if not any(r.told for r in linked) or any(r.told and r.exploited for r in linked):
        return False
    # the product was just called exploited, and no numbers show that it was another flaw
    return not any(r.ours and r.recent and r.exploited and not (r.cves and cves) for r in rest)


def _next(db: DB, now: dt.datetime, today: dt.date, most: int) -> Any:
    """Write down the story to tell now and return it, or None. The newest first."""

    def ago(**span: int) -> str:
        return (now - dt.timedelta(**span)).strftime(runs.FORMAT)

    with store.write(db) as c:
        told = c.execute("SELECT COUNT(*) FROM story_alerts WHERE at > ?", (ago(days=1),))
        if told.fetchone()[0] >= most:
            return None
        rested, day = ago(days=REST), (today - dt.timedelta(days=REST)).isoformat()
        due = c.execute(
            "SELECT i.id, i.title, i.text, i.kit, i.story, i.exploited, s.title AS source,"
            " EXISTS (SELECT 1 FROM story_alerts a WHERE a.at > ?"
            "  AND (a.kit = i.kit OR a.story = i.story))"
            " OR EXISTS (SELECT 1 FROM items o WHERE o.day > ?"
            "  AND (o.story = i.story OR (o.urgent = 1 AND o.kit = i.kit))) AS resting"
            " FROM items i JOIN sources s ON s.id = i.source_id"
            " WHERE i.urgent = 1 AND i.kit IS NOT NULL AND i.day IS NULL"
            " AND i.fetched > ? AND i.published BETWEEN ? AND ?"
            " ORDER BY i.published DESC, i.id DESC",
            (
                rested,
                day,
                ago(hours=FRESH),
                ago(days=1),
                ago(hours=-1),  # a clock may be off; a feed that dates an entry ahead is not news
            ),
        ).fetchall()
        for row in due:
            if row["resting"] and not (
                row["exploited"] and _again(row, _reports(c, row, rested, day, ago(days=MEMORY)))
            ):
                continue
            c.execute(
                "INSERT INTO story_alerts (at, kit, story, exploited, cves)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    now.strftime(runs.FORMAT),
                    row["kit"],
                    row["story"],
                    row["exploited"],  # NULL from before it was asked: counts as exploited
                    " ".join(sorted(numbers(row["title"], row["text"]))),
                ),
            )
            return row
        return None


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
