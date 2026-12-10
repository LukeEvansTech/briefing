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
