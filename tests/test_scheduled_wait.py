"""A scheduled run that finds another one going waits for it; one started by hand does not."""

import datetime as dt
import threading
from types import SimpleNamespace

import pytest
from briefing import edition, fetch, letter, web
from briefing.db import EDITION, EDITION_LOCK, FETCH, FETCH_LOCK
from fieldkit import net, runs, scheduler

from . import data

KINDS = {
    "fetch": (FETCH, FETCH_LOCK, "/runs/now", "/runs?run=busy"),
    "edition": (EDITION, EDITION_LOCK, "/runs/editions/now", "/runs/editions?run=busy"),
}


@pytest.fixture
def jobs(settings, made, monkeypatch):
    """The app, its database and the jobs it gives the scheduler, caught instead of started."""
    client, db, _ = made
    s = settings(BRIEFING_FAKE_LLM="1", BRIEFING_TZ="Pacific/Auckland")
    caught = {}

    def start(_expr, tz, job, name):
        assert tz == s.common.timezone  # the wait is worked out in this zone
        caught[name] = job

    far = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)  # the wait is a part of this
    monkeypatch.setattr(scheduler, "next_time", lambda *_: far)
    monkeypatch.setattr(scheduler, "missed", lambda *_: False)
    monkeypatch.setattr(edition, "catch_up_due", lambda *_: False)
    monkeypatch.setattr(scheduler, "start", start)
    monkeypatch.setattr(runs, "EVERY", 0.02)
    monkeypatch.setattr(runs, "LONGEST", 20.0)
    monkeypatch.setattr(net, "open_public", data.no_page)
    monkeypatch.setattr(fetch.Reader, "read", lambda *_: (data.entries(1), None, None))
    fetch.store(db, data.source(db), data.entries(2))
    web.start_jobs(db, s, client.app.state.copier)
    return client, db, caught


def rows(db, kind):
    found = db.all(f"SELECT trigger, status FROM {KINDS[kind][0].runs} ORDER BY id")
    return [(r["trigger"], r["status"]) for r in found]


@pytest.mark.parametrize("kind", KINDS)
def test_it_waits_for_the_lock_and_run_now_is_refused_at_once(jobs, kind):
    client, db, caught = jobs
    ledger, lock, now, busy = KINDS[kind]
    due = threading.Thread(target=caught[kind], daemon=True)
    with ledger.only(db, lock) as mine:
        assert mine
        due.start()
        due.join(0.5)
        assert due.is_alive()  # refused, and still waiting
        pressed = client.post(now, follow_redirects=False)
        assert pressed.headers["location"] == busy
        assert not rows(db, kind)
    due.join(15)
    assert not due.is_alive()
    assert rows(db, kind) == [("schedule", "success")]


@pytest.mark.parametrize("kind", KINDS)
def test_giving_up_is_told_once_and_again_after_a_run_that_worked(jobs, kind, monkeypatch):
    _, db, caught = jobs
    ledger, lock, *_ = KINDS[kind]
    told = []
    monkeypatch.setattr(runs, "LONGEST", 0.1)
    monkeypatch.setattr(
        letter.notify, "send", lambda _u, title, *_a, **_k: told.append(title) or "sent"
    )
    for _ in range(2):
        with ledger.only(db, lock):
            caught[kind]()
        assert told == [f"Problem: the {kind} failed"]
    caught[kind]()  # the lock is free: this one works
    with ledger.only(db, lock):
        caught[kind]()
    assert told == [f"Problem: the {kind} failed"] * 2


@pytest.mark.parametrize("kind", KINDS)
def test_a_run_that_failed_or_crashed_is_not_tried_again(jobs, kind, monkeypatch):
    _, db, caught = jobs
    if kind == "fetch":
        monkeypatch.setattr(fetch.Reader, "read", data.no_page)
        caught[kind]()
        monkeypatch.setattr(fetch, "sources", data.no_page)
    else:
        monkeypatch.setattr(letter, "deliver", lambda *_: "failed: SMTPException")
        caught[kind]()
        monkeypatch.setattr(edition, "built", data.no_page)
    assert rows(db, kind) == [("schedule", "failed")]
    with pytest.raises(OSError):
        caught[kind]()
    assert rows(db, kind) == [("schedule", "failed")] * 2


def test_an_edition_that_waited_past_midnight_is_still_its_own_days(jobs, monkeypatch):
    _, db, caught = jobs
    tonight = dt.date.today()
    clock = [tonight]
    monkeypatch.setattr(edition, "today", lambda _tz: clock[0].isoformat())
    due = threading.Thread(target=caught["edition"], daemon=True)
    with EDITION.only(db, EDITION_LOCK):
        due.start()
        due.join(0.3)
        assert due.is_alive()
        clock[0] += dt.timedelta(days=1)  # midnight passes before the lock is free
    due.join(15)
    assert [r["day"] for r in db.all("SELECT day FROM days")] == [tonight.isoformat()]


@pytest.mark.parametrize("newest, caught_up", [(fetch.SORT, ["start"]), ("manual", [])])
def test_a_sort_does_not_hide_a_missed_fetch_at_start_up(made, monkeypatch, newest, caught_up):
    client, db, s = made
    old = FETCH.start(db, "schedule")
    FETCH.finish(db, old, status="success")
    ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    db.run("UPDATE fetch_runs SET started = ? WHERE id = ?", ago.strftime(runs.FORMAT), old)
    FETCH.finish(db, FETCH.start(db, newest), status="success")
    ran = []
    monkeypatch.setattr(scheduler, "start", lambda *_: None)
    monkeypatch.setattr(edition, "catch_up_due", lambda *_: False)
    monkeypatch.setattr(fetch, "run", lambda _db, _s, trigger: ran.append(trigger))
    # the catch-up, run here instead of on its own thread
    monkeypatch.setattr(web.threading, "Thread", lambda target, **_: SimpleNamespace(start=target))
    web.start_jobs(db, s, client.app.state.copier)
    assert ran == caught_up
