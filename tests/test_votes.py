"""Votes: toggling, reversal and the stale-form check."""

from briefing import votes
from briefing.db import topic_scores

from . import data


def setup(db, n=3):
    sid = data.source(db)
    ids = data.items(db, sid, data.entries(n))
    db.run("UPDATE items SET section = 'ai'")
    return sid, ids


def version(db, i):
    return db.one("SELECT version FROM items WHERE id = ?", i)["version"]


def scores(db, sid):
    return db.one("SELECT score FROM sources WHERE id = ?", sid)["score"], topic_scores(db).get(
        "ai", 0.0
    )


def test_up_change_and_clear_reverse_exactly(db):
    sid, (a, b, _) = setup(db)
    assert votes.vote(db, a, 1, version(db, a)) == "saved"
    assert votes.vote(db, b, 1, version(db, b)) == "saved"
    assert scores(db, sid) == (2.0, 2.0)
    votes.vote(db, a, -1, version(db, a))  # change: up to down takes two
    assert scores(db, sid) == (0.0, 0.0)
    votes.vote(db, a, -1, version(db, a))  # press again: clear
    assert db.one("SELECT vote FROM items WHERE id = ?", a)["vote"] == 0
    assert scores(db, sid) == (1.0, 1.0)
    votes.vote(db, b, 1, version(db, b))
    assert scores(db, sid) == (0.0, 0.0)


def test_scores_stay_within_twenty(db):
    sid, ids = setup(db, 25)
    for i in ids:
        votes.vote(db, i, -1, version(db, i))
    assert scores(db, sid) == (-20.0, -20.0)


def test_stale_vote_changes_nothing(db):
    sid, (a, *_) = setup(db)
    old = version(db, a)
    votes.vote(db, a, 1, old)
    assert votes.vote(db, a, -1, old) == "stale"
    assert db.one("SELECT vote FROM items WHERE id = ?", a)["vote"] == 1
    assert scores(db, sid) == (1.0, 1.0)


def test_missing_item(db):
    assert votes.vote(db, 999, 1, 1) == "missing"


def test_deleting_a_source_takes_its_votes_out_of_the_topic_scores(db):
    from briefing import sources

    sid, (a, *_) = setup(db)
    keep = data.source(db, "Other", "https://other.example/feed")
    (b,) = data.items(db, keep, data.entries(1, prefix="Kept"))
    db.run("UPDATE items SET section = 'ai' WHERE id = ?", b)
    votes.vote(db, a, 1, version(db, a))
    votes.vote(db, b, -1, version(db, b))
    assert topic_scores(db)["ai"] == 0.0
    v = db.one("SELECT version FROM sources WHERE id = ?", sid)["version"]
    assert sources.delete(db, sid, v) == "deleted"
    assert db.one("SELECT COUNT(*) AS n FROM items WHERE source_id = ?", sid)["n"] == 0
    assert topic_scores(db)["ai"] == -1.0


def test_a_vote_before_sorting_counts_once_the_item_is_sorted(db):
    import json

    from briefing import sort

    sid = data.source(db)
    (a,) = data.items(db, sid, data.entries(1))
    votes.vote(db, a, 1, version(db, a))  # from Search, before the item has a section
    assert "ai" not in topic_scores(db)
    sort.run(db, data.Model(json.dumps({"items": [{"id": a, "section": "ai"}]})))
    assert topic_scores(db)["ai"] == 1.0


def statements(monkeypatch):
    """Every SQL statement run on a connection opened from here on, in order."""
    import sqlite3

    import fieldkit.db

    seen: list[str] = []
    real = sqlite3.connect

    def connect(*a, **kw):
        c = real(*a, **kw)
        c.set_trace_callback(seen.append)
        return c

    monkeypatch.setattr(fieldkit.db.sqlite3, "connect", connect)
    return seen


def first_after_pragmas(seen):
    return next(s for s in seen if not s.startswith("PRAGMA"))


def test_a_vote_begins_its_write_before_it_reads(db, monkeypatch):
    _, (a, _, _) = setup(db)
    v = version(db, a)
    seen = statements(monkeypatch)
    votes.vote(db, a, 1, v)
    assert first_after_pragmas(seen) == "BEGIN IMMEDIATE"


def test_deleting_a_source_begins_its_write_before_it_reads(db, monkeypatch):
    from briefing import sources

    sid, _ = setup(db)
    seen = statements(monkeypatch)
    sources.delete(db, sid, 1)
    assert first_after_pragmas(seen) == "BEGIN IMMEDIATE"


def test_changing_a_source_begins_its_write_before_it_reads(db, monkeypatch):
    from briefing import sources

    sid, _ = setup(db)
    seen = statements(monkeypatch)
    sources.change(db, sid, 1, {"title": "New"})
    assert first_after_pragmas(seen) == "BEGIN IMMEDIATE"


def test_a_reason_toggles_and_the_last_one_off_clears_the_vote(db):
    sid, (a, _, _) = setup(db)

    def state():
        row = db.one("SELECT vote, reasons FROM items WHERE id = ?", a)
        return row["vote"], row["reasons"]

    votes.vote(db, a, 1, version(db, a))
    votes.vote(db, a, -1, version(db, a), "thin")  # an up vote becomes a down with its reason
    assert state() == (-1, "thin") and scores(db, sid) == (-1.0, -1.0)
    votes.vote(db, a, -1, version(db, a), "clickbait")
    assert state() == (-1, "thin,clickbait") and scores(db, sid) == (-1.0, -1.0)
    votes.vote(db, a, -1, version(db, a), "thin")
    votes.vote(db, a, -1, version(db, a), "clickbait")
    assert state() == (0, "") and scores(db, sid) == (0.0, 0.0)
    votes.vote(db, a, -1, version(db, a), "repeat")
    votes.vote(db, a, 1, version(db, a))  # a thumbs up drops the reasons
    assert state() == (1, "")


def test_a_reason_must_be_a_known_one_on_a_thumbs_down(db):
    _, (a, _, _) = setup(db)
    for pressed, reason in ((-1, "<script>"), (1, "thin")):
        try:
            votes.vote(db, a, pressed, version(db, a), reason)
        except ValueError:
            continue
        raise AssertionError("accepted")


def test_a_vote_given_as_off_topic_is_kept_under_its_new_name(db):
    from briefing.db import migrate

    _, (a, _, _) = setup(db)
    db.run("UPDATE items SET vote = -1, reasons = 'off topic,thin' WHERE id = ?", a)
    with db.tx() as c:
        migrate(c)
    assert db.one("SELECT reasons FROM items WHERE id = ?", a)["reasons"] == "not interested,thin"
