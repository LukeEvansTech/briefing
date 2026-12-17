"""A saved edition can outlive its first mail attempt."""

from briefing import edition, letter

from . import data
from .test_edition import answer, sorted_items


def test_a_rejected_mail_retries_the_same_edition_after_restart(settings, db, monkeypatch):
    import datetime as dt

    from briefing.db import open_db

    s = settings(
        BRIEFING_PUBLIC_URL="https://briefing.example",
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="from@example.test",
        BRIEFING_MAIL_TO="to@example.test",
        BRIEFING_EDITION_SCHEDULE="15 6 * * *",
    )
    ids = sorted_items(db, 2)
    model = data.Model(answer)
    day = "2026-12-10"
    late = dt.datetime(2026, 12, 10, 7, tzinfo=dt.timezone.utc)
    send = letter.deliver
    attempts = []

    def relay(*args):
        attempts.append(args[6])
        return "failed: SMTPRecipientsRefused" if len(attempts) == 1 else "sent"

    monkeypatch.setattr(letter, "deliver", lambda *args: send(*args, send=relay))
    run_id, said = edition.run(db, s, day=day, model=model, read=lambda _url: "")
    assert said == "failed: SMTPRecipientsRefused"
    assert db.one("SELECT status FROM edition_runs WHERE id = ?", run_id)["status"] == "failed"
    calls = len(model.prompts)
    again = open_db(db.path)
    assert edition.catch_up_due(again, s, late)
    assert edition.run(again, s, day=day, model=model)[1] == "sent"
    assert not edition.catch_up_due(again, s, late)
    assert edition.run(again, s, day=day, model=model)[1] == edition.ALREADY
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert [
        r["id"] for r in again.all("SELECT id FROM items WHERE day = ? ORDER BY id", day)
    ] == ids
    assert len(model.prompts) == calls


def test_a_disconnect_or_a_quiet_day_is_never_retried_automatically(settings, db, monkeypatch):
    s = settings(
        BRIEFING_PUBLIC_URL="https://briefing.example",
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="a@example.test",
        BRIEFING_MAIL_TO="b@example.test",
    )
    sorted_items(db, 1)
    edition.run(db, s, model=data.Model(answer), read=lambda _url: "", mail=False)
    monkeypatch.setattr(letter, "deliver", lambda *_a: 1 / 0)
    for state in (
        "",
        "off",
        "sent",
        "failed: SMTPServerDisconnected",
        "failed: 1 recipient(s) refused",
        letter.UNCONFIRMED,
    ):
        db.run("UPDATE days SET mail_state = ?", state)
        said = edition.run(db, s)[1]
        assert said == (state if state.startswith("failed") else edition.ALREADY)
