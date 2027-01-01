"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and the phone reads.

An item "in an edition" has a ``day``: its story was ranked that day. A pick is one item, the
one the edition showed for its story, so a story several sources carried is a pick for one of
them. Items are kept for good, but removing a source removes its items, and its part in every
figure here but the typical edition, which is what each edition counted when it was built.
Nothing records a story being opened or read, so nothing here counts that."""

from __future__ import annotations

import collections
import datetime as dt
import sqlite3
import statistics
from typing import Any
from zoneinfo import ZoneInfo

from fieldkit import pages
from fieldkit import reports as fk

from . import letter
from .config import LABELS, SLUGS
from .view import HAS_ITEMS
from .votes import REASONS

ENOUGH = 20  # a source with fewer items in editions has too few for its share of picks to mean much
SHOWN = 10  # rows at each end of the sources, and of the kit and customer entries
VOTES = 5  # a week with fewer votes makes a wild share
NOTHING = "Nothing read yet."


def share(part: int, whole: int) -> str:
    """``part`` of ``whole`` as a whole percent. A few of many are not "0%", nor nearly all "100%"."""
    if not whole:
        return ""
    percent = round(100 * part / whole)
    if part and not percent:
        return "under 1%"
    return "over 99%" if percent == 100 and part < whole else f"{percent}%"


def long(day: dt.date) -> str:
    return f"{day.day} {day:%b %Y}"


def glance(con: sqlite3.Connection) -> dict[str, Any]:
    """The tiles: the editions, a typical one, and how far what was read got."""
    n = con.execute(
        "SELECT COUNT(*) items, COALESCE(SUM(day IS NOT NULL), 0) placed,"
        " COALESCE(SUM(pick), 0) picks, COALESCE(SUM(pick AND vote IS NOT NULL), 0) judged,"
        " COUNT(vote) votes, COALESCE(SUM(vote IS 'good'), 0) good FROM items"
    ).fetchone()
    # ``mailed_at`` is when this build was delivered: a resend that failed later leaves it, and a
    # rebuild clears it. A delivered day is an edition though its sources, and items, are gone.
    days = con.execute(
        "SELECT mailed_at, counts FROM days d"
        f" WHERE d.mailed_at IS NOT NULL OR {HAS_ITEMS}"  # nosec B608
    ).fetchall()
    if not n["items"] and not days:  # with every source removed, the mailed editions are still told
        return fk.stats("So far", [], empty=NOTHING)
    mailed = sum(r["mailed_at"] is not None for r in days)
    sources = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(EXISTS"
        " (SELECT 1 FROM items i WHERE i.source_id = s.id AND i.pick)), 0) picked FROM sources s"
    ).fetchone()
    counts = [letter.counts(r) for r in days]

    def median(key: str) -> int | None:
        # a day's counts are JSON an older version wrote: a key may be missing
        values = [c[key] for c in counts if isinstance(c.get(key), (int, float))]
        return round(statistics.median(values)) if values else None

    unknown = "its counts were not kept" if days else "no edition built yet"
    typical: tuple[Any, ...] = ("A typical edition", None, unknown)
    stories, items, picks = median("stories"), median("items"), median("picks")
    if stories is not None and items is not None and picks is not None:
        words = f"from {items:,} items, with {pages.count(picks, 'pick')}"
        typical = (typical[0], pages.count(stories, "story", "stories", sep=True), words)

    of_items = ("Items read", 0, "none stored now")
    if n["items"]:
        reached = f"{share(n['placed'], n['items'])} reached an edition"
        of_items = ("Items read", n["items"], reached)

    def of(label: str, part: int, whole: int, none: str) -> tuple[Any, ...]:
        return (label, f"{part:,} of {whole:,}", share(part, whole)) if whole else (label, 0, none)

    return fk.stats(
        "So far",
        [
            ("Editions mailed", mailed, f"of {len(days):,} built"),
            typical,
            of_items,
            of("Sources with a pick", sources["picked"], sources["n"], "no sources"),
            of("Picks voted on", n["judged"], n["picks"], "no picks yet"),
            of("Good votes", n["good"], n["votes"], "no votes yet"),
        ],
        note="Counted from everything still stored: removing a source removes its items. A typical"
        " edition is the median of what each edition counted when it was built.",
        empty=NOTHING,
    )


def judged(con: sqlite3.Connection) -> tuple[list[sqlite3.Row], list[sqlite3.Row], str]:
    """The sources with enough items in editions to judge, as the highest and the lowest by the
    share of those items that became picks, and the sentence saying what they cover."""
    rows = con.execute(
        # feeds that share a title keep their number, as in an alert (fetch.plain_names)
        "SELECT CASE WHEN (SELECT COUNT(*) FROM sources o WHERE o.title = s.title) > 1"
        " THEN s.title || ' (#' || s.id || ')' ELSE s.title END title,"
        " COUNT(*) n, COALESCE(SUM(i.pick), 0) picks FROM items i"
        " JOIN sources s ON s.id = i.source_id WHERE i.day IS NOT NULL AND s.enabled = 1"
        " GROUP BY s.id HAVING COUNT(*) >= ?",
        (ENOUGH,),
    ).fetchall()
    on = con.execute("SELECT COUNT(*) n FROM sources WHERE enabled = 1").fetchone()["n"]
    rows.sort(key=lambda r: (-r["picks"] / r["n"], -r["n"], r["title"]))
    top = [r for r in rows[:SHOWN] if r["picks"]]
    rest = sorted(rows[len(top) :], key=lambda r: (r["picks"] / r["n"], -r["n"], r["title"]))
    covers = (
        f"Covers the {len(rows):,} of {on:,} sources turned on with {ENOUGH} or more such items."
    )
    return top, rest[:SHOWN], covers


def earning(top: list[sqlite3.Row], covers: str) -> dict[str, Any]:
    return fk.bars(
        "Sources that earn their place",
        [
            (
                r["title"],
                100 * r["picks"] / r["n"],
                f"{share(r['picks'], r['n'])} · {r['picks']:,} of {r['n']:,}",
            )
            for r in top
        ],
        of=100,
        note="The share of each source's items in editions that became picks, highest first."
        f" {covers} In one edition, a story several sources carried is a pick for one of them only.",
        empty=f"No source has {ENOUGH} items in editions and a pick yet.",
    )


def fewest(low: list[sqlite3.Row]) -> dict[str, Any]:
    return fk.table(
        "Sources with the fewest picks",
        ["Source", "Items", "Picks", "Share"],
        [(r["title"], f"{r['n']:,}", f"{r['picks']:,}", share(r["picks"], r["n"])) for r in low],
        note="The lowest of the same sources by the same measure: the feeds to think about"
        " dropping. Among equals, the one with more items comes first.",
        empty="No other source has enough items in editions yet.",
    )


def good_votes(con: sqlite3.Connection, tz: str) -> dict[str, Any]:
    """The share of each week's votes that were Good. ``fk.trend`` words a value with no unit
    and a change as a percent of it, which misreads for a share, so the words are written here."""
    zone = ZoneInfo(tz)
    weeks: dict[dt.date, list[int]] = {}
    for r in con.execute("SELECT vote, voted_at FROM items WHERE vote IS NOT NULL"):
        at = pages.moment(r["voted_at"])
        if at is None:  # a vote with no time has no week
            continue
        day = at.astimezone(zone).date()
        tally = weeks.setdefault(day - dt.timedelta(days=day.weekday()), [0, 0])
        tally[0] += r["vote"] == "good"
        tally[1] += 1
    kept = sorted((monday, good, n) for monday, (good, n) in weeks.items() if n >= VOTES)
    said = ""
    if kept:
        week, good, n = kept[-1]
        said = f"{share(good, n)} of votes were Good in the week of {long(week)} ({good} of {n})"
        before = kept[:-1]
        good, n = sum(g for _, g, _ in before), sum(n for *_, n in before)
        said += (
            f", against {share(good, n)} over the {pages.count(len(before), 'week')} shown before"
            f" it ({good} of {n})."
            if before
            else ", the only week shown."
        )
    empty = f"No week has {VOTES} votes yet."
    one = fk.panel(
        "", [(w, round(100 * g / n)) for w, g, n in kept], sentence=said, empty=empty, join=True
    )
    for point, (week, good, n) in zip(one["points"], kept):
        words = f"{share(good, n)} · {good} of {pages.count(n, 'vote')}"
        point["label"] = f"Week of {long(week)} · {words}"
    note = (
        "Each point is a week, Monday to Sunday: the percent of its votes that were Good. A week"
        f" with fewer than {VOTES} votes is left out, as a few votes make a wild share."
    )
    if weeks:
        note += f" Weeks shown: {len(kept)} of {len(weeks)} with votes."
    return fk.trend("Good votes each week", [], note=note, empty=empty) | {"panels": [one]}


def misses(con: sqlite3.Connection) -> dict[str, Any]:
    """Bad votes for each reason. One vote can give several."""
    counts: dict[str, int] = dict.fromkeys(REASONS, 0)
    bad = given = 0
    for r in con.execute("SELECT reasons FROM items WHERE vote = 'bad'"):
        had = {reason for reason in (r["reasons"] or "").split(",") if reason in counts}
        bad += 1
        given += bool(had)
        for reason in had:
            counts[reason] += 1
    rows = sorted(((k, v) for k, v in counts.items() if v), key=lambda row: -row[1])
    return fk.bars(
        "Why stories miss",
        [(reason.capitalize(), n, pages.count(n, "vote")) for reason, n in rows],
        note=f"The reasons given with a Bad vote: {given:,} of"
        f" {pages.count(bad, 'Bad vote', sep=True)} gave one. A vote can give several, so the bars"
        " can add up to more.",
        empty="No Bad vote with a reason yet.",
    )


def about(con: sqlite3.Connection) -> dict[str, Any]:
    """Picks in each section, the most first."""
    counts: collections.Counter[str] = collections.Counter()
    for r in con.execute("SELECT section, COUNT(*) n FROM items WHERE pick = 1 GROUP BY 1"):
        counts[r["section"] if r["section"] in LABELS else "other"] += r["n"]
    total = sum(counts.values())
    rows = sorted(counts.items(), key=lambda row: (-row[1], SLUGS.index(row[0])))
    return fk.bars(
        "What the picks are about",
        [
            (LABELS[slug], n, f"{pages.count(n, 'pick', sep=True)} · {share(n, total)}")
            for slug, n in rows
        ],
        note=f"Every pick so far, by the section it was sorted into. Each share is of all"
        f" {pages.count(total, 'pick', sep=True)}.",
        empty="No picks yet.",
    )


def in_the_news(con: sqlite3.Connection, column: str, title: str, whose: str) -> dict[str, Any]:
    """Stories about each entry of the kit or customer list, and how many of them were picked.
    A story is one however many sources carried it or editions picked it, and it was picked when
    any report of it was: a pick takes the tag of another report of its story (``letter.beside``).
    """
    rows = con.execute(
        f"WITH tagged AS (SELECT DISTINCT {column} name, COALESCE(story, '#' || id) story"  # nosec B608
        f" FROM items WHERE COALESCE({column}, '') != ''),"
        " picked AS (SELECT DISTINCT COALESCE(story, '#' || id) story FROM items WHERE pick = 1)"
        " SELECT t.name, COUNT(*) stories, COUNT(p.story) picked FROM tagged t"
        " LEFT JOIN picked p ON p.story = t.story GROUP BY t.name"
        " ORDER BY stories DESC, picked DESC, t.name"
    ).fetchall()
    note = (
        f"Stories read about each entry of {whose}, in an edition or not, and how many of them an"
        " edition picked. A story counts once, however many sources carried it."
    )
    if len(rows) > SHOWN:
        note += f" Shows the {SHOWN} of {len(rows)} entries with the most stories."
    return fk.bars(
        title,
        [
            (
                r["name"],
                r["stories"],
                f"{pages.count(r['stories'], 'story', 'stories', sep=True)} · {r['picked']:,} picked",
            )
            for r in rows[:SHOWN]
        ],
        note=note,
        empty=f"No story about {whose} yet.",
    )


def build(con: sqlite3.Connection, tz: str = "UTC") -> list[dict[str, Any]]:
    """Every section, the most telling first, all read on the one connection ``mount`` gives."""
    top, low, covers = judged(con)
    return [
        glance(con),
        earning(top, covers),
        fewest(low),
        good_votes(con, tz),
        misses(con),
        about(con),
        in_the_news(con, "kit", "Your kit in the news", "your kit list"),
        in_the_news(con, "customer", "Customer technology in the news", "your customer list"),
    ]
