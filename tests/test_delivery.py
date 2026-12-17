"""A saved edition can outlive its first mail attempt."""

import datetime as dt

import pytest
from briefing import edition, letter
from briefing.db import open_db

from . import data
from .test_edition import answer, sorted_items

DAY = "2026-12-10"
LATE = dt.datetime(2026, 12, 10, 7, tzinfo=dt.timezone.utc)


@pytest.fixture
def mail_settings(settings):
    return settings(
        BRIEFING_PUBLIC_URL="https://briefing.example",
        BRIEFING_SMTP_HOST="mail.example.test",
        BRIEFING_MAIL_FROM="from@example.test",
        BRIEFING_MAIL_TO="to@example.test",
        BRIEFING_EDITION_SCHEDULE="15 6 * * *",
    )


@pytest.mark.parametrize(
    "refusal",
    ["failed: SMTPRecipientsRefused", "failed: SMTPDataError", "failed: ConnectionRefusedError"],
)
def test_a_rejected_mail_retries_the_same_edition_after_restart(
    mail_settings, db, monkeypatch, refusal
):
    ids = sorted_items(db, 2)
    model = data.Model(answer)
    send = letter.deliver
    attempts = []

    def relay(*args):
        attempts.append(args[6])
        return refusal if len(attempts) == 1 else "sent"

    monkeypatch.setattr(letter, "deliver", lambda *args: send(*args, send=relay))
    run_id, said = edition.run(db, mail_settings, day=DAY, model=model, read=lambda _url: "")
    assert said == refusal
    assert db.one("SELECT status FROM edition_runs WHERE id = ?", run_id)["status"] == "failed"
    calls = len(model.prompts)
    again = open_db(db.path)
    assert edition.catch_up_due(again, mail_settings, LATE)
    assert edition.run(again, mail_settings, day=DAY, model=model)[1] == "sent"
    assert not edition.catch_up_due(again, mail_settings, LATE)
    assert edition.run(again, mail_settings, day=DAY, model=model)[1] == edition.ALREADY
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert [
        r["id"] for r in again.all("SELECT id FROM items WHERE day = ? ORDER BY id", DAY)
    ] == ids
    assert len(model.prompts) == calls


def test_a_disconnect_or_a_quiet_day_is_never_retried_automatically(mail_settings, db, monkeypatch):
    sorted_items(db, 1)
    edition.run(
        db, mail_settings, day=DAY, model=data.Model(answer), read=lambda _url: "", mail=False
    )
    monkeypatch.setattr(letter, "deliver", lambda *_args: pytest.fail("sent twice"))
    for state in (
        "",
        "off",
        "sent",
        "failed: SMTPServerDisconnected",
        "failed: TimeoutError",
        "failed: OSError",
        "failed: unknown",
        "failed: 1 recipient(s) refused",
        letter.UNCONFIRMED,
    ):
        db.run("UPDATE days SET mail_state = ?", state)
        assert not edition.catch_up_due(db, mail_settings, LATE)
        said = edition.run(db, mail_settings, day=DAY)[1]
        assert said == (state if state.startswith("failed") else edition.ALREADY)


def test_restart_after_acceptance_before_recording_the_result(mail_settings, db, monkeypatch):
    sorted_items(db, 1)
    edition.run(
        db, mail_settings, day=DAY, model=data.Model(answer), read=lambda _url: "", mail=False
    )

    def lost_history(*_args, **_kwargs):
        raise OSError("full disk")

    with monkeypatch.context() as patch:
        patch.setattr(letter.notify, "keep", lost_history)
        with pytest.raises(OSError, match="full disk"):
            letter.deliver(db, mail_settings, DAY, send=lambda *_args: "sent")

    again = open_db(db.path)
    monkeypatch.setattr(letter, "deliver", lambda *_args: pytest.fail("sent twice"))
    assert not edition.catch_up_due(again, mail_settings, LATE)
    assert edition.run(again, mail_settings, day=DAY)[1] == letter.UNCONFIRMED
