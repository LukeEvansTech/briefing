"""The hourly job: read every enabled source, store new items, then sort them. A Reddit source
is read once for each edition, by the fetch in the two hours before it (``reddit_since``): the
day's top posts are what the edition needs, and each read is an API call.

A source that fails keeps its last error and a count of failures in a row; what it stored
before stays. The run is partial when some sources failed and failed when all did. Each source
is a row of the run in the ledger, and sorting is one more.
"""

from __future__ import annotations

import datetime as dt
import functools
import logging
import re
import time
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from croniter import croniter
from fieldkit import health, notify, runs, scheduler
from fieldkit.db import DB

from . import alerts, feeds, models, reddit, sort
from .config import MAX_AGE_DAYS, Settings
from .db import FETCH, FETCH_LOCK, write
from .feeds import Entry, FeedError
from .sources import spoken

log = logging.getLogger(__name__)
SORTING = "sorting"
LEFT = "left unsorted"
SORT = "sort"  # the trigger of a sort-only run: it reads no source, so it is never a fetch
READS = "trigger != 'sort'"  # for the ledger's queries: every run but the sort-only ones
# a fetch that read something; a sort-only run never counts, whatever its status
DELIVERED = f"status IN ('success', 'partial') AND {READS}"
REDDIT_LEAD = dt.timedelta(hours=2)  # how long before the edition its Reddit read may be
REMOVED = "removed"  # store's note when the source was deleted while it was read


def reason(e: Exception) -> str:
    """A failure safe to store: FeedError text is written by this app; anything else is named
    by its type alone, because its text can carry a URL or a key."""
    return str(e)[:200] if isinstance(e, FeedError) else type(e).__name__


class Reader:
    """What reads one source: a feed by conditional GET, or Reddit's top posts."""

    def __init__(self, s: Settings, opener: Any = None, transport: Any = None) -> None:
        self.s = s
        self.opener = opener
        self.reddit: reddit.Reddit | None = None
        if s.reddit_on:
            kw = {"transport": transport} if transport else {}
            self.reddit = reddit.Reddit(s.reddit_id, s.reddit_secret, s.reddit_refresh, **kw)

    def read(self, src: Any) -> tuple[list[Entry] | None, str | None, str | None]:
        """(entries or None when unchanged, etag, modified)."""
        if src["kind"] == "reddit":
            if self.reddit is None:
                raise FeedError("Reddit credentials are not set")
            return self.reddit.top(reddit.subreddit(src["url"]), src["limit_n"]), None, None
        kw = {"opener": self.opener} if self.opener else {}
        got = feeds.fetch(src["url"], src["etag"], src["modified"], **kw)
        if got.body is None:
            return None, got.etag, got.modified
        return feeds.parse(got.body, got.url or src["url"]), got.etag, got.modified


AT_ONCE = 4  # feeds a fetch reads together, and how many answers wait to be stored


class _Read:
    """One feed's answer, read ahead on a pool thread and given to ``read_one`` in its turn."""

    def __init__(self, reader: Reader, src: Any) -> None:
        began = time.monotonic()
        self.got, self.error = None, None
        try:
            self.got = reader.read(src)
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.error = e
        self.seconds = time.monotonic() - began

    @classmethod
    def ahead(cls, reader: Reader, src: Any) -> _Read | None:
        """None for Reddit: its client keeps one token, so it is read in turn."""
        return None if src["kind"] == "reddit" else cls(reader, src)

    def read(self, _src: Any) -> tuple[list[Entry] | None, str | None, str | None]:
        if self.error:
            raise self.error
        assert self.got is not None  # nosec B101: set when there is no error
        return self.got


def _ahead(
    pool: ThreadPoolExecutor, reader: Reader, srcs: list[Any]
) -> Iterator[tuple[Any, _Read | None]]:
    """Each source with its read, in the sources' order, at most ``AT_ONCE`` reads ahead."""
    waiting: deque[tuple[Any, Future[_Read | None]]] = deque()
    for src in srcs:
        waiting.append((src, pool.submit(_Read.ahead, reader, src)))
        if len(waiting) == AT_ONCE:
            first, read = waiting.popleft()
            yield first, read.result()
    for first, read in waiting:
        yield first, read.result()


UNDATED = 10  # entries with no date stored from one read, in feed order: their age is unknown
PER_READ = 60  # new items stored from one read of one source, newest first


def newest_first(entries: list[Entry]) -> list[Entry]:
    """Dated entries newest first, then undated ones in the feed's own order (feeds list
    newest first)."""
    dated = sorted(
        (e for e in entries if e.published), key=lambda e: e.published or "", reverse=True
    )
    return dated + [e for e in entries if not e.published]


def store(
    db: DB, source_id: int, entries: list[Entry], max_age_days: int = MAX_AGE_DAYS
) -> tuple[int, str]:
    """Store what is new, at most ``PER_READ`` a read: on every read, only entries published in
    the last ``max_age_days`` (older ones are skipped, never stored, so a read never reaches back
    into a feed's archive), and at most ``UNDATED`` new entries with no date, in feed order.
    Returns (how many were stored, a note when a cap left entries out, else ''). An item seen
    before (same source, same guid) is left as it is."""
    stamp = runs.now()
    floor = (runs.parse(stamp) - dt.timedelta(days=max_age_days)).strftime(runs.FORMAT)
    chosen = [e for e in newest_first(entries) if not e.published or e.published >= floor]
    note = ""
    added = undated = 0
    with write(db) as c:  # so a delete cannot land between the check and the insert
        if not c.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone():
            return 0, REMOVED
        for e in chosen:
            if added >= PER_READ:
                note = (
                    f"Stored the newest {PER_READ} new items of this read; the rest were left out."
                )
                break
            if not e.published and undated >= UNDATED:  # dated ones come first: none is lost
                seen = c.execute(
                    "SELECT 1 FROM items WHERE source_id = ? AND guid = ?", (source_id, e.guid)
                ).fetchone()
                if not seen:
                    note = f"Stored {UNDATED} new undated items of this read; the rest wait."
                    break
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO items (source_id, guid, url, title, text, author,"
                " published, fetched, picture) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    e.guid,
                    e.url,
                    e.title,
                    e.text,
                    e.author,
                    e.published,
                    stamp,
                    e.picture,
                ),
            )
            added += cur.rowcount
            undated += cur.rowcount if not e.published else 0
    return added, note


def reddit_since(db: DB, s: Settings, now: dt.datetime | None = None) -> str | None:
    """The time (UTC, as ``last_ok`` is kept) a Reddit source must have been read since, or
    None when no read is due. An edition's window opens ``REDDIT_LEAD`` before its day's first
    edition time, or at the last fetch before that time when that is earlier (a fetch schedule
    with no run in the lead). Today's and tomorrow's editions are looked at while unbuilt (a
    restart past the edition time still reads before the catch-up builds today's).
    So each source is read once for each edition, by the first fetch in its window, and again
    only after a failed read."""
    # edition imports this module
    from . import edition  # pylint: disable=import-outside-toplevel,cyclic-import

    now = now or dt.datetime.now(dt.timezone.utc)
    tz = s.common.timezone
    today = dt.date.fromisoformat(edition.today(tz, now))
    days = [
        d for d in (today, today + dt.timedelta(days=1)) if not edition.built(db, d.isoformat())
    ]
    opened = []
    for day in days:
        try:
            window = _reddit_window(s, day)
        except Exception as e:  # pylint: disable=broad-exception-caught
            # a schedule with no time left: no Reddit read for it, and the feeds still read
            log.warning("no Reddit window for %s: %s", day, type(e).__name__)
            continue
        if window <= now:
            opened.append(window)
    return max(opened).strftime(runs.FORMAT) if opened else None


def _reddit_window(s: Settings, day: dt.date) -> dt.datetime:
    """When the Reddit read for ``day``'s edition may begin (UTC)."""
    tz = s.common.timezone
    midnight = dt.datetime.combine(day, dt.time(), ZoneInfo(tz))
    first = scheduler.next_time(s.edition_schedule, tz, midnight - dt.timedelta(microseconds=1))
    first = first.astimezone(dt.timezone.utc)  # two real hours across a clock change
    last = croniter(s.fetch_schedule, first.astimezone(ZoneInfo(tz))).get_prev(dt.datetime)
    return min(first - REDDIT_LEAD, last.astimezone(dt.timezone.utc))


def sources(
    db: DB, s: Settings, only: int | None = None, now: dt.datetime | None = None
) -> list[Any]:
    """The sources a fetch reads: enabled ones, or the one asked for. Reddit sources are left
    out while Reddit has no credentials (the Sources page says so), and are read once for each
    edition (``reddit_since``). One source asked for by name is always read."""
    rows = db.all(
        "SELECT * FROM sources WHERE (? IS NULL AND enabled = 1) OR id = ? ORDER BY id",
        only,
        only,
    )
    # the edition's schedule is read only when a Reddit source is in question
    since = (
        reddit_since(db, s, now)
        if s.reddit_on and only is None and any(r["kind"] == "reddit" for r in rows)
        else None
    )

    def read(r: Any) -> bool:
        if r["kind"] != "reddit":
            return True
        if not s.reddit_on:
            return False
        return only is not None or (since is not None and (r["last_ok"] or "") < since)

    return [r for r in rows if read(r)]


def read_one(
    db: DB,
    reader: Reader | _Read,
    src: Any,
    dry_run: bool = False,
    max_age_days: int = MAX_AGE_DAYS,
) -> tuple[int | None, str | None]:
    """Read and store one source; (new items, None), (None, error), or (None, None) when the
    source was deleted while it was read."""
    try:
        entries, etag, modified = reader.read(src)
    except Exception as e:  # pylint: disable=broad-exception-caught
        why = reason(e)
        log.warning("source %s not read: %s", src["id"], why)
        if not dry_run:
            db.run(
                "UPDATE sources SET last_error = ?, fail_count = fail_count + 1 WHERE id = ?",
                why,
                src["id"],
            )
        return None, why
    if dry_run:
        return len(entries or []), None
    added, note = store(db, src["id"], entries, max_age_days) if entries else (0, "")
    if note == REMOVED:
        return None, None
    if note:  # entries were left out: without a validator the next read gets the feed again
        etag = modified = None
    if isinstance(entries, feeds.Entries) and entries.capped:
        # Repeating an unchanged feed would give the same selection.
        limit = f"Read only the newest {feeds.ENTRIES_MAX:,} feed entries."
        note = f"{limit} {note}".strip()
    db.run(
        "UPDATE sources SET etag = ?, modified = ?, last_ok = ?, last_error = NULL,"
        " fail_count = 0, capped = CASE WHEN ? != '' THEN ? ELSE capped END WHERE id = ?",
        etag,
        modified,
        runs.now(),
        note,
        f"{runs.now()} {note}",
        src["id"],
    )
    return added, None


def run(
    db: DB,
    s: Settings,
    trigger: str = "schedule",
    only: int | None = None,
    reader: Reader | None = None,
    sort_model: Any = None,
) -> int:
    """One fetch; its id in the ledger, or 0 when another fetch holds the lock."""
    with FETCH.only(db, FETCH_LOCK) as mine:
        if not mine:
            return 0
        FETCH.mark_interrupted(db)  # holding the lock, so nothing marked running is alive
        return _run(db, s, trigger, only, reader or Reader(s), sort_model)


def start(db: DB, s: Settings, trigger: str = "manual") -> bool | str:
    """A fetch in the background, for "Fetch now"."""
    return runs.begin(db, lambda t: run(db, s, t) > 0, trigger, name=FETCH_LOCK)


def scheduled(db: DB, s: Settings) -> bool | str:
    """The schedule's fetch, which waits for the lock instead of being lost."""
    return runs.scheduled(db, s.common, s.fetch_schedule, lambda t: run(db, s, t) > 0, noun="fetch")


def plain_names(db: DB) -> Callable[[str], str | None]:
    """For an alert: a ledger row's name to its feed's title now, or None for a stage such as
    ``sorting``. Feeds that share a title keep their number."""
    names: dict[int, str] = {}
    for r in db.all("SELECT id, title FROM sources"):
        names[r["id"]] = spoken(r["title"])
    shared = Counter(names.values())

    def name(row: str) -> str | None:
        found = re.search(r" \(#(\d+)\)$", row)
        title = names.get(int(found[1])) if found else None
        return f"{title} (#{found[1]})" if found and title and shared[title] > 1 else title

    return name


@functools.cache
def watch(db: DB) -> health.Watch:
    """Whether each feed still works, under its title as it is now. One for each database, so that
    the alert, the pages and the phone share an answer."""
    return health.Watch(
        ledger=FETCH,
        naming=lambda: plain_names(db),
        items=("item", "items"),
        counts_new=True,  # a fetch records the items it stored for the first time
    )


def _run(db: DB, s: Settings, trigger: str, only: int | None, reader: Reader, model: Any) -> int:
    run_id = FETCH.start(db, trigger)
    try:
        read_any = False
        errors: list[str] = []
        with ThreadPoolExecutor(AT_ONCE) as pool:
            # Stored one at a time in the sources' own order; only the reads overlap.
            for src, got in _ahead(pool, reader, sources(db, s, only)):
                began = time.monotonic()
                try:
                    added, error = read_one(db, got or reader, src, max_age_days=s.max_age_days)
                except Exception as e:  # pylint: disable=broad-exception-caught
                    log.warning("source %s not stored: %s", src["id"], reason(e))
                    added, error = None, reason(e)
                name = f"{src['title']} (#{src['id']})"
                if added is None and error is None:
                    FETCH.source(db, run_id, f"{name} removed while being read", 0)
                    continue
                took = time.monotonic() - began + (got.seconds if got else 0)
                FETCH.source(db, run_id, name, added, error, took)
                if error is None:
                    read_any = True
                else:
                    errors.append(error)
        if s.llm_on:
            sort_stage(db, FETCH, run_id, model or models.sorter(s), s.sort_max)
            tell(db, s)
        # Sorting what was stored before does not make a fetch in which every source failed
        # any less failed.
        why = None
        if errors and not read_any:
            why = errors[0] if len(set(errors)) == 1 else f"all {len(errors)} sources failed"
        FETCH.finish(db, run_id, error=why, common=s.common, noun="fetch", sources=watch(db))
    except Exception as e:
        # the alert first: a write that fails (a full disk) must not silence it
        notify.crashed(db, s.common, e, noun="fetch")
        FETCH.finish(db, run_id, status="failed", error=type(e).__name__)
        raise
    return run_id


def tell(db: DB, s: Settings) -> None:
    """The story alerts. One that cannot be sent never fails the fetch."""
    try:
        alerts.run(db, s)
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("story alerts not sent: %s", type(e).__name__)


def sort_stage(
    db: DB, ledger: runs.Ledger, run_id: int, model: Any, limit: int, window: Any = None
) -> int:
    """Sort what is waiting, newest first, as the run's ``sorting`` row, then a ``left
    unsorted`` row with how many still wait. Returns that number."""
    began = time.monotonic()
    asked = min(sort.waiting(db, window), limit)
    done, failed = sort.run(db, model, limit, window)
    missed = max(asked - done, 0) if failed else 0
    took = time.monotonic() - began
    if failed and not done:
        error: str | None = "the model gave no usable answer"
    else:  # an error text, not just the partial flag: the ledger reads only the error
        error = f"{missed} items not sorted" if failed else None
    ledger.source(
        db, run_id, SORTING, None if failed and not done else done, error, took, bool(failed)
    )
    left = sort.waiting(db, window)
    ledger.source(db, run_id, LEFT, left, None, 0.0, left > 0)
    return left


def sort_only(db: DB, s: Settings, model: Any = None) -> int:
    """Sorting with no reading, for the ``sort`` command: a fetch run with one row. Its id, or 0
    when a fetch holds the lock."""
    with FETCH.only(db, FETCH_LOCK) as mine:
        if not mine:
            return 0
        FETCH.mark_interrupted(db)
        run_id = FETCH.start(db, SORT)
        try:
            sort_stage(db, FETCH, run_id, model or models.sorter(s), s.sort_max)
            # its own noun: a sort reads no source, so it must not clear a failed fetch's mark
            FETCH.finish(db, run_id, common=s.common, noun="sort", shown=lambda _row: None)
        except Exception as e:
            FETCH.finish(db, run_id, status="failed", error=type(e).__name__)
            raise
        return run_id


def dry_run(
    db: DB, s: Settings, only: int | None = None, reader: Reader | None = None
) -> list[str]:
    """What a fetch would read, without storing anything."""
    use = reader or Reader(s)
    out = []
    for src in sources(db, s, only):
        n, error = read_one(db, use, src, dry_run=True)
        out.append(f"{src['title']}: {'FAILED (' + error + ')' if error else f'{n} entries'}")
    return out
