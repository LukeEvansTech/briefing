"""Every run from the command line leaves its record in the ledger."""

from briefing import __main__ as cli
from briefing import fetch
from briefing.db import open_db
from fieldkit import health, net, push

from . import data


def stages(db, table, run_id):
    return [
        r["name"]
        for r in db.all(f"SELECT name FROM {table} WHERE run_id = ? ORDER BY rowid", run_id)
    ]


def test_sort_and_edition_commands_record_their_runs(settings, capsys, monkeypatch):
    monkeypatch.setattr(net, "open_public", data.no_page)
    s = settings(BRIEFING_FAKE_LLM="1")
    db = open_db(s.common.db_path)
    sid = data.source(db)
    fetch.store(db, sid, data.entries(3))
    assert cli.main(["sort"]) == 0
    run = db.one("SELECT * FROM fetch_runs ORDER BY id DESC LIMIT 1")
    assert run["trigger"] == fetch.SORT and run["status"] == "success"
    assert stages(db, "fetch_run_sources", run["id"]) == [fetch.SORTING, fetch.LEFT]

    assert cli.main(["edition", "--no-mail"]) == 0
    assert "already built" not in capsys.readouterr().out  # a new build says so
    run = db.one("SELECT * FROM edition_runs ORDER BY id DESC LIMIT 1")
    assert run["finished"] and run["status"] == "success"  # unread pages are routine
    assert stages(db, "edition_run_sources", run["id"]) == [
        fetch.SORTING,
        fetch.LEFT,
        "candidates",
        "ranked",
        "same event",
        "articles",
        "mail",
        "copies",
    ]
    articles = db.one(
        "SELECT * FROM edition_run_sources WHERE run_id = ? AND name = 'articles'", run["id"]
    )
    assert articles["count"] == 0 and not articles["partial"]  # every page fell back to feed text

    assert cli.main(["edition", "--no-mail"]) == 0  # already built: still a run
    assert "already built" in capsys.readouterr().out
    assert db.one("SELECT COUNT(*) AS n FROM edition_runs")["n"] == 2
    assert cli.main(["edition", "--dry-run"]) == 0
    assert db.one("SELECT COUNT(*) AS n FROM edition_runs")["n"] == 2


def test_failed_model_set_up_is_still_a_failed_run(settings, monkeypatch):
    from briefing import edition, models

    s = settings()
    db = open_db(s.common.db_path)

    def broken(_s):
        raise ValueError("no model")

    monkeypatch.setattr(models, "writer", broken)
    try:
        edition.run(db, s, mail=False)
    except ValueError:
        pass
    assert db.one("SELECT status FROM edition_runs")["status"] == "failed"


def test_a_crashed_run_sends_a_problem_alert(settings, monkeypatch):
    from briefing import edition, letter, models

    s = settings()
    db = open_db(s.common.db_path)
    alerts = []

    def kept(_urls, title, body, link, *_a, **kw):
        alerts.append((title, body, link, kw["collapse"]))
        return "sent"

    def broken(*_a, **_k):
        raise ValueError("a feed's own words")

    monkeypatch.setattr(letter.notify, "send", kept)
    monkeypatch.setattr(models, "writer", broken)
    monkeypatch.setattr(fetch, "sources", broken)
    for run, quiet in (
        (lambda: edition.run(db, s, mail=False), True),
        (lambda: edition.run(db, s), False),
    ):
        try:
            run()
        except ValueError:
            pass
        assert bool(alerts) is not quiet  # a build by hand with --no-mail tells no one
    try:
        fetch.run(db, s)
    except ValueError:
        pass
    # the error's name, never its message; the link is that job's Runs page
    assert alerts == [
        ("Problem: the edition crashed", "ValueError", "/runs/editions", "edition-crashed"),
        ("Problem: the fetch crashed", "ValueError", "/runs", "fetch-crashed"),
    ]


def test_a_crash_is_told_even_when_the_run_cannot_be_closed(settings, monkeypatch):
    import pytest
    from briefing import edition, letter
    from fieldkit import runs

    s = settings()
    db = open_db(s.common.db_path)
    alerts = []

    def full(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(letter.notify, "send", lambda _u, title, *_a, **_k: alerts.append(title))
    monkeypatch.setattr(runs.Ledger, "finish", full)
    for run in (fetch.run, edition.run):
        with pytest.raises(OSError):
            run(db, s)
    assert alerts == ["Problem: the fetch crashed", "Problem: the edition crashed"]


def test_a_fetch_that_reads_no_source_says_so_once(settings, monkeypatch):
    from briefing import letter
    from briefing.feeds import FeedError

    s = settings(BRIEFING_FAKE_LLM="1")  # sorting works, and does not make the fetch any better
    db = open_db(s.common.db_path)
    first = data.source(db)
    data.source(db, "Other", "https://other.example/feed")
    alerts = []

    def kept(_urls, title, body, *_a, **_k):
        alerts.append((title, body.split(". ")[0]))
        return "sent"

    class Reader:
        def __init__(self, *errors):
            self.errors = errors

        def read(self, src):
            error = self.errors[src["id"] != first]
            if error:
                raise FeedError(error)
            return data.entries(1), None, None

    monkeypatch.setattr(letter.notify, "send", kept)
    down = Reader("HTTP 503", "HTTP 503")
    fetch.run(db, s, reader=down)
    fetch.run(db, s, reader=down)  # still down: already told
    assert alerts == [("Problem: the fetch failed", "Reason: HTTP 503")]
    fetch.sort_only(db, s)  # reads no source, so the fetch is still down
    fetch.run(db, s, reader=down)
    assert len(alerts) == 1
    fetch.run(db, s, reader=Reader("HTTP 503", None))  # one source read is a fetch that worked
    assert len(alerts) == 1
    fetch.run(db, s, reader=Reader("HTTP 503", "HTTP 404"))
    assert alerts[1:] == [("Problem: the fetch failed", "Reason: all 2 sources failed")]


def test_an_edition_whose_mail_is_not_sent_says_so_once(settings, monkeypatch):
    from briefing import edition, letter

    s = settings(BRIEFING_FAKE_LLM="1")
    db = open_db(s.common.db_path)
    fetch.store(db, data.source(db), data.entries(3))
    alerts = []

    def kept(_urls, title, body, link, *_a, **_k):
        alerts.append((title, body.split(". ")[0], link))
        return "sent"

    monkeypatch.setattr(letter.notify, "send", kept)
    monkeypatch.setattr(letter, "deliver", lambda *_a, **_k: "failed: SMTPServerDisconnected")
    for _ in range(2):
        run_id, said = edition.run(db, s, rebuild=True, read=lambda _u: "")
        assert said == "failed: SMTPServerDisconnected"
        row = db.one("SELECT status FROM edition_runs WHERE id = ?", run_id)
        assert row["status"] == "failed"
    reason = "Reason: the mail was not sent (SMTPServerDisconnected)"
    assert alerts == [("Problem: the edition failed", reason, "/runs/editions")]


def four_days(db, run):
    """Run it on four days in a row: each run so far is moved a day back after it."""
    for _ in range(4):
        run()
        for table in ("fetch_runs", "edition_runs"):
            db.run(f"UPDATE {table} SET started = datetime(started, '-1 day')")


def test_a_feed_down_for_three_days_is_told_by_its_title(settings, monkeypatch):
    from briefing.feeds import FeedError

    s = settings(BRIEFING_FAKE_LLM="1")
    db = open_db(s.common.db_path)
    good = data.source(db)
    data.source(db, "Sample Feed", "https://a.example/feed")
    data.source(db, "https://b.example/private-key/feed", "https://b.example/private-key/feed")
    data.source(db, "https://[draft]", "https://e.example/feed")
    twins = [data.source(db, "Twin", f"https://{n}.example/feed") for n in ("c", "d")]
    alerts = []
    down = set(range(1, 10)) - {good}

    class Reader:
        def read(self, src):
            if src["id"] in down:
                raise FeedError("HTTP 503")
            return data.entries(1), None, None

    monkeypatch.setattr(
        "fieldkit.notify._apprise", lambda _u, *said: alerts.append(said[:2]) or "sent"
    )
    four_days(db, lambda: fetch.run(db, s, reader=Reader()))
    names = ("A feed", "b.example", "Sample Feed", f"Twin (#{twins[0]})", f"Twin (#{twins[1]})")
    said = [f"{name}: The site had an error of its own, for 3 days." for name in names]
    end = "No more alerts about each until it has recovered."
    assert alerts == [("Problem: 5 sources need a look", "\n".join([*said, end]))]
    found, _ = health.survey(db, fetch.watch(db), s.common.timezone)
    assert [h.name for h in found if h.state == "down"] == list(names)

    # every feed down: the failed fetch says so, and sorting does not count as a feed read
    alerts.clear()
    db.run("DELETE FROM fetch_runs")
    db.run("DELETE FROM fetch_run_sources")
    db.run("DELETE FROM kv WHERE key LIKE 'fk_sources_told%'")
    down.add(good)
    four_days(db, lambda: fetch.run(db, s, reader=Reader()))
    assert [title for title, _ in alerts] == ["Problem: the fetch failed"]


def test_a_mail_that_fails_for_days_is_told_once(settings, monkeypatch):
    from briefing import edition, letter

    s = settings(BRIEFING_FAKE_LLM="1")
    db = open_db(s.common.db_path)
    fetch.store(db, data.source(db), data.entries(3))
    alerts = []
    monkeypatch.setattr(
        "fieldkit.notify._apprise", lambda _u, title, *_a: alerts.append(title) or "sent"
    )
    monkeypatch.setattr(letter, "deliver", lambda *_a, **_k: "failed: SMTPServerDisconnected")
    four_days(db, lambda: edition.run(db, s, rebuild=True, read=lambda _u: ""))
    assert alerts == ["Problem: the edition failed"]


def test_push_test_reports_when_no_phone_is_signed_up(settings, capsys):
    settings()
    assert cli.main(["push-test"]) == 0
    assert capsys.readouterr().out.strip()  # a sentence, with no phone and no key to send with


def test_push_forget_requires_one_match(db, capsys):
    for token in ("a" * 64, "a" * 8 + "b" * 56, "c" * 64):
        push.register(db, token, "production")
    for device in ("", "dddddddd", "aaaaaaaa"):
        assert cli.main(["push-forget", device]) == 1
        assert capsys.readouterr().out.startswith("failed:")
        assert len(push.phones(db)) == 3
    assert cli.main(["push-forget", "cccccccc"]) == 0
    assert capsys.readouterr().out.strip() == "removed"
    assert [p["device"] for p in push.phones(db)] == ["aaaaaaaa", "aaaaaaaa"]


def test_a_failed_fetch_run_exits_non_zero(settings, monkeypatch):
    settings()

    def failed(db, *_a):
        run_id = fetch.FETCH.start(db, "manual")
        fetch.FETCH.finish(db, run_id, status="failed", error="every source failed")
        return run_id

    monkeypatch.setattr(fetch, "run", failed)
    assert cli.main(["fetch"]) == 1


def test_a_day_must_be_a_real_date(settings):
    import pytest
    from briefing import edition

    s = settings()
    db = open_db(s.common.db_path)
    for bad in ("2026-13-10", "2026-02-30", "2026-1-5", " 2026-01-05", "20260105"):
        with pytest.raises(ValueError):
            edition.run(db, s, day=bad, mail=False, model=data.Model(""))
        with pytest.raises(SystemExit):
            cli.main(["edition", "--no-mail", "--day", bad])
    assert db.one("SELECT COUNT(*) AS n FROM days")["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM edition_runs")["n"] == 0


def test_an_edition_whose_mail_failed_exits_non_zero(settings, monkeypatch):
    from briefing import letter

    s = settings(BRIEFING_FAKE_LLM="1")
    db = open_db(s.common.db_path)
    fetch.store(db, data.source(db), data.entries(2))
    monkeypatch.setattr(net, "open_public", data.no_page)
    monkeypatch.setattr(letter, "deliver", lambda *_a, **_k: "failed: SMTP refused")
    assert cli.main(["edition"]) == 1


def test_a_sort_only_run_is_not_a_fetch(settings):
    from fieldkit import runs

    s = settings(BRIEFING_FAKE_LLM="1")
    db = open_db(s.common.db_path)
    fetch.store(db, data.source(db), data.entries(2))
    assert cli.main(["sort"]) == 0
    assert db.one("SELECT trigger FROM fetch_runs")["trigger"] == fetch.SORT
    assert fetch.FETCH.last_success(db, fetch.DELIVERED) == 0.0  # the gauge
    assert fetch.FETCH.last_started(db, fetch.READS) == 0.0  # so the catch-up still runs
    run_id = fetch.run(
        db, s, "schedule", reader=type("R", (), {"read": lambda *_a: ([], None, None)})()
    )
    assert fetch.FETCH.last_success(db, fetch.DELIVERED) > 0
    assert (
        fetch.FETCH.last_started(db, fetch.READS)
        == runs.parse(
            db.one("SELECT started FROM fetch_runs WHERE id = ?", run_id)["started"]
        ).timestamp()
    )


def test_a_sort_that_leaves_items_out_is_partial(settings):
    s = settings()
    db = open_db(s.common.db_path)
    ids = data.items(db, data.source(db), data.entries(3))
    import json as _json

    model = data.Model(_json.dumps({"items": [{"id": ids[0], "section": "ai"}]}))
    run_id = fetch.sort_only(db, s, model)
    row = db.one("SELECT status FROM fetch_runs WHERE id = ?", run_id)
    assert row["status"] == "partial"
    sorting = db.one(
        "SELECT count, error FROM fetch_run_sources WHERE run_id = ? AND name = ?",
        run_id,
        fetch.SORTING,
    )
    assert sorting["count"] == 1 and sorting["error"] == "2 items not sorted"


def test_every_feed_says_whether_it_works(made):
    client, db, s = made
    data.source(db, "Sample Feed", "https://a.example/feed")

    class Reader:
        def read(self, _src):
            return data.entries(2), None, None

    fetch.run(db, s, reader=Reader())
    assert "See each source" in client.get("/runs").text
    assert "See each source" not in client.get("/runs/editions").text
    page = client.get("/runs/sources").text
    assert "Sample Feed" in page and "sorting" not in page
    assert client.get("/api/v1/source-health/sample-feed").json()["latest"] == 2
    # the app's own list of feeds keeps its route
    assert "outages" not in client.get("/api/v1/sources").json()
