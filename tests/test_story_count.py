"""How many stories a day says it has, when a source is deleted while the day is built."""

import json

from briefing import edition

from . import data
from .test_edition import answer, two_sources


def test_a_story_two_sources_carry_is_counted_when_one_is_deleted_mid_build(settings, db):
    s = settings()
    ids, more = two_sources(db)
    db.run("UPDATE items SET story = 'shared' WHERE id IN (?, ?)", ids[1], more[0])
    db.run("UPDATE items SET story = NULL WHERE id = ?", more[1])  # counts as a story of its own
    gone = db.one("SELECT source_id FROM items WHERE id = ?", ids[0])["source_id"]

    def read(_url):
        db.run("DELETE FROM sources WHERE id = ?", gone)
        return ""

    _, said = edition.run(db, s, mail=False, model=data.Model(answer), read=read)
    assert said == "built"
    counts = json.loads(db.one("SELECT counts FROM days")["counts"])
    assert (counts["items"], counts["stories"]) == (2, 2)  # the shared one and the one with no key


def test_a_merged_story_outlives_its_leader_in_the_count(settings, db):
    s = settings()
    ids, more = two_sources(db)
    gone = db.one("SELECT source_id FROM items WHERE id = ?", ids[0])["source_id"]

    def read(_url):
        db.run("DELETE FROM sources WHERE id = ?", gone)
        return ""

    model = data.Model(answer, same=json.dumps({"same": [[ids[0], more[0]]]}))
    edition.run(db, s, mail=False, model=model, read=read)
    counts = json.loads(db.one("SELECT counts FROM days")["counts"])
    assert (counts["items"], counts["stories"]) == (2, 2)
    kept = db.one("SELECT story FROM items WHERE id = ?", more[0])["story"]
    assert kept == f"story {ids[0]}"  # it took the deleted leader's key
