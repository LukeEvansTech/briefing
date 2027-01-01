"""Pages. Sign-in is the cluster's job: the route sits behind the gateway sign-in. Every write
is a plain form POST, refused cross-site (``guard.same_origin``), and carries the version the
page showed, so an out-of-date form changes nothing."""

from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import (
    api,
    archive,
    bookmarks,
    design,
    guard,
    mail,
    metrics,
    pages,
    people,
    reddit,
)
from fieldkit import reports as fkreports
from fieldkit import (
    runs,
    scheduler,
    verdict,
)
from fieldkit.db import DB

from . import copies
from . import db as store
from . import edition, fetch, letter, phone, phone_setup, reports, sources, view, votes
from .config import SECTIONS, Settings
from .db import EDITION, EDITION_LOCK, FETCH, FETCH_LOCK, open_db

HERE = Path(__file__).parent
APP = "briefing"
IDENTITY = letter.IDENTITY
TABS = [
    ("today", "Today", "/"),
    ("days", "Days", "/days"),
    ("saved", "Saved", "/saved"),
    ("sources", "Sources", "/sources"),
    ("profile", "Profile", "/profile"),
    ("reports", "Reports", "/reports"),
    ("runs", "Runs", "/runs"),
    ("notifications", "Notifications", "/notifications"),
    ("settings", "Settings", "/settings"),
]
ITEMS = ("item", "items")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
LOCAL = re.compile(r"/(?![/\\])[\x21-\x7e]*")
NOTES = {
    "saved": ("ok", "Saved."),
    "unchanged": ("", "Nothing changed."),
    "stale": (
        "warn",
        "This page was out of date, so nothing was changed. Here is how it stands now.",
    ),
    "added": ("ok", "Source added."),
    "deleted": ("ok", "Source removed."),
    "kept": (
        "warn",
        "That source has saved articles, so it was not removed. Unsave them first, or turn it off.",
    ),
}
RUN_CODES = {
    "started": ("ok", "Started."),
    "busy": ("warn", "That job is already running."),
    "built": ("", "Today's edition is already built."),
}


def back_to(text: str, default: str = "/") -> str:
    """A page of this app to return to after a form, never another site."""
    return text if LOCAL.fullmatch(text or "") else default


def still_searched(request: Request, back: str) -> str:
    """``back`` with the search typed since the page was drawn, which only its address holds."""
    try:
        now = urlsplit(request.headers.get("referer", ""))
    except ValueError:
        return back
    if now.path != back.partition("?")[0]:
        return back
    return f"{now.path}?{now.query}" if now.query else now.path


CUT = (
    " The address below is cut to its host and path: the part after ? was taken out (and any"
    " sign-in), so type it in full again."
)


def page_number(request: Request) -> int:
    text = request.query_params.get("page", "1")
    if not (text.isascii() and text.isdigit() and 0 < len(text) < 10 and int(text) > 0):
        raise HTTPException(400, "Page must be a whole number from 1.")
    return int(text)


def redirect(path: str, note: str, anchor: str = "") -> RedirectResponse:
    sep = "&" if "?" in path else "?"
    return RedirectResponse(f"{path}{sep}note={note}{anchor}", status_code=303)


def create_app(  # pylint: disable=too-many-locals,too-many-statements
    s: Settings, opened: DB | None = None, start_scheduler: bool = False
) -> FastAPI:
    db = opened or open_db(s.common.db_path)
    tz = s.common.timezone
    app = FastAPI(
        title="briefing",
        docs_url=None,
        redoc_url=None,
        # No login here, so no CSRF cookie: a write another site made the browser send is refused.
        dependencies=[Depends(guard.same_origin)],
    )
    hosts = guard.allowed_hosts(s.allowed_hosts, s.common.public_url)
    guard.warn_if_open(hosts, setting="BRIEFING_ALLOWED_HOSTS")
    # Closed by default: with no host configured only this machine's own names are served.
    app.add_middleware(guard.HostGuard, hosts=hosts or frozenset())
    copier = app.state.copier = copies.Copier(db, s)
    tpl = Jinja2Templates(directory=HERE / "templates")
    pages.register(tpl.env, IDENTITY, TABS, tz=tz)
    tpl.env.globals["sections"] = SECTIONS
    tpl.env.globals["reasons"] = votes.REASONS
    tpl.env.globals["flag"] = letter.flag
    tpl.env.filters["dayname"] = pages.day  # a day is already local: no zone given
    tpl.env.filters["reddit"] = lambda url, chosen=None: reddit.link(db, s.common, url, chosen)
    design.mount(app)
    reddit.mount(app, tpl, db=db, version=s.common.version)

    def status_items() -> list[tuple[str, str]]:
        last = db.one(
            f"SELECT * FROM {FETCH.runs} WHERE trigger != ? ORDER BY id DESC LIMIT 1",  # nosec B608
            fetch.SORT,
        )
        made = view.edition(db)
        items = [
            pages.run_item(
                last, runs.busy(db, FETCH_LOCK), "Last fetch", "Fetching now", "No fetch yet"
            )
        ]
        if runs.busy(db, EDITION_LOCK):
            items.append(("", "Building the edition now"))
        elif made:
            state = made["mail_state"] or "not mailed"
            items.append(("", f"Last edition {pages.day(made['day'])}: {state}"))
        return items

    def page(request: Request, name: str, nav: str, **ctx: Any) -> Any:
        said = NOTES.get(request.query_params.get("note", ""))
        base = {
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
            "nav": nav,
            "reddit_client": reddit.client(db),  # read once for the page's links
            "status_items": status_items(),
            "notices": [said] if said else [],
            "here": request.url.path + (f"?{request.url.query}" if request.url.query else ""),
        }
        return tpl.TemplateResponse(request, name, {**base, **ctx})

    @app.get("/", response_class=HTMLResponse)
    def today(request: Request, day: str = ""):
        # Older messages and previews name a day. New mail uses /editions/{key}.
        row = view.edition(db, day)
        found = letter.content(db, row["day"]) if row else None
        return page(request, "today.html", "today", day=row, page=found)

    @app.get("/editions/{key}", response_class=HTMLResponse)
    def email(request: Request, key: str):
        found = letter.saved_mail(db, key)
        if found is None:
            raise pages.not_found("This email edition is unavailable.", "Open Today", "/")
        return page(
            request,
            "today.html",
            "today",
            day={"day": found["day"]},
            page=found,
            archived=True,
            notices=[("", found["notice"])] if found["notice"] else [],
        )

    @app.get("/days", response_class=HTMLResponse)
    def days(request: Request, q: str = ""):
        found = view.days(db, page_number(request), q.strip())
        return page(request, "days.html", "days", **found)

    @app.get("/days/{day}", response_class=HTMLResponse)
    def one_day(request: Request, day: str):
        row = db.one("SELECT * FROM days WHERE day = ?", day) if DAY.fullmatch(day) else None
        if row is None:
            raise pages.not_found("No edition for that day.", "Open Days", "/days")
        q = request.query_params
        if q.get("item", "").isdigit():  # a link from Search: open the page that shows it
            n = view.day_page_of(db, day, int(q["item"])) or 1
            return RedirectResponse(f"/days/{day}?page={n}#item-{q['item']}", status_code=303)
        found = view.day_items(db, day, q, page_number(request))
        query = {k: q[k] for k in ("q", "section", "source", "picks", "unvoted") if q.get(k)}
        return page(
            request, "day.html", "days", day=row, query=query, counts=letter.counts(row), **found
        )

    @app.get("/search", response_class=HTMLResponse)
    def search(request: Request, q: str = ""):
        found = view.search(db, q, page_number(request))
        return page(request, "search.html", "today", q=q, **found)

    @app.get("/article.js")
    def article_script():
        return FileResponse(HERE / "article.js", media_type="application/javascript")

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def article(request: Request, item_id: int):
        found = copies.view(db, copier.opened_by(request), item_id)
        if found is None:
            raise pages.not_found("This story is no longer here.", "Open Today", "/")
        return page(request, "article.html", "today", a=found)

    @app.post("/items/{item_id}/vote")
    def vote(
        request: Request,
        item_id: int,
        rating: str = Form(...),
        version: int = Form(...),
        back: str = Form("/"),
    ):
        # what fieldkit's rating buttons post: good, bad or bad:<reason>
        way, _, reason = rating.partition(":")
        if way not in votes.NUMBER or (reason and (way != "bad" or reason not in votes.REASONS)):
            raise HTTPException(400, "A vote is up or down, and a thumbs down may carry a reason.")
        said = votes.vote(db, item_id, way, version, reason)
        if said == "missing":
            raise pages.not_found("No such item.", "Open Today", "/")
        return redirect(back_to(still_searched(request, back)), said, f"#item-{item_id}")

    @app.get("/sources", response_class=HTMLResponse)
    def source_list(request: Request):
        q = request.query_params
        query = {k: q[k] for k in ("q", "section", "enabled", "failing") if q.get(k)}
        return page(
            request,
            "sources.html",
            "sources",
            rows=view.sources(db, q),
            query=query,
            reddit_on=reddit_ok(),
            form={},
            error="",
        )

    def reddit_ok() -> bool:
        """False only when a Reddit source is listed but cannot be read."""
        return s.reddit_on or not db.one("SELECT 1 FROM sources WHERE kind = 'reddit' LIMIT 1")

    def check_source(f: dict) -> None:
        """Read a new source once before it is saved; raises ValueError with what went wrong."""
        if f["kind"] == "reddit" and not s.reddit_on:
            return  # cannot be read until Reddit has credentials; the page says so
        try:
            fetch.Reader(s).read({**f, "etag": None, "modified": None})
        except Exception as e:  # pylint: disable=broad-exception-caught
            raise ValueError(f"It could not be read: {fetch.reason(e)}.") from None

    @app.post("/sources", response_class=HTMLResponse)
    def add_source(  # pylint: disable=too-many-arguments
        request: Request,
        kind: str = Form("rss"),
        title: str = Form(""),
        url: str = Form(""),
        section: str = Form("other"),
        limit: str = Form("5"),
    ):
        # never echo a password or a query string (where a private feed keeps its key) back
        # whatever kind is selected: anything shaped like an address is cut, a bare r/name is not
        is_address = kind == "rss" or "://" in url or "@" in url
        shown_url = sources.shown(url.strip()) if is_address else url
        cut = is_address and shown_url != url.strip()
        form = {"kind": kind, "title": title, "url": shown_url, "section": section, "limit": limit}
        try:
            n = int(limit) if limit.strip().isdigit() else 0
            sources.add(db, sources.clean(kind, title, url, section, n), check_source)
        except ValueError as e:
            return page(
                request,
                "sources.html",
                "sources",
                rows=view.sources(db, {}),
                query={},
                reddit_on=reddit_ok(),
                form=form,
                error=str(e) + (CUT if cut else ""),
            )
        return redirect("/sources", "added")

    @app.post("/sources/{source_id}/enabled")
    def set_enabled(
        request: Request,
        source_id: int,
        enabled: int = Form(...),
        version: int = Form(...),
        back: str = Form("/sources"),
    ):
        said = sources.change(db, source_id, version, {"enabled": int(bool(enabled))})
        back = back_to(still_searched(request, back), "/sources")
        return redirect(back, said if said != "missing" else "stale")

    @app.post("/sources/{source_id}/edit")
    def edit_source(
        request: Request,
        source_id: int,
        section: str = Form(...),
        limit: int = Form(...),
        version: int = Form(...),
    ):
        if section not in dict(SECTIONS) or not 1 <= limit <= 100:
            raise HTTPException(400, "Section or limit is not one of the choices.")
        said = sources.change(db, source_id, version, {"section": section, "limit_n": limit})
        back = back_to(still_searched(request, "/sources"), "/sources")
        return redirect(back, said if said != "missing" else "stale")

    @app.post("/sources/{source_id}/delete")
    def delete_source(request: Request, source_id: int, version: int = Form(...)):
        said = sources.delete(db, source_id, version)
        back = back_to(still_searched(request, "/sources"), "/sources")
        return redirect(back, said if said != "missing" else "stale")

    @app.get("/profile", response_class=HTMLResponse)
    def profile(request: Request):
        texts = {n: store.text(db, n) for n in store.TEXTS}
        return page(
            request, "profile.html", "profile", words=view.TEXTS, texts=texts, **view.learned(db)
        )

    @app.post("/profile/{name}")
    def save_profile(name: str, value: str = Form(""), version: int = Form(...)):
        if name not in store.TEXTS:
            raise pages.not_found("No such text.", "Open Profile", "/profile")
        if store.text(db, name)["text"] == value.replace("\r\n", "\n").strip():
            return redirect("/profile", "unchanged", f"#{name}")
        ok = store.save_text(db, name, value.replace("\r\n", "\n").strip(), version)
        return redirect("/profile", "saved" if ok else "stale", f"#{name}")

    def runs_context(other: str):
        def ctx(_request: Request) -> dict:
            return {
                "nav": "runs",
                "version": s.common.version,
                "sign_out_url": s.common.sign_out_url,
                "other": other,
                "run_codes": RUN_CODES,
            }

        return ctx

    pages.runs_page(
        app,
        tpl,
        db=db,
        ledger=FETCH,
        items=ITEMS,
        tz=tz,
        template="runs.html",
        schedule=lambda: s.fetch_schedule if start_scheduler and s.scheduler else None,
        alive=lambda _row: runs.busy(db, FETCH_LOCK),
        title="Fetches",
        noun="fetch",
        doing="Fetching",
        plural="fetches",
        context=runs_context("editions"),
        source_seconds=True,
        sources=fetch.watch(db),
    )
    pages.runs_page(
        app,
        tpl,
        db=db,
        path="/runs/editions",
        ledger=EDITION,
        items=("item", "items"),
        tz=tz,
        template="runs.html",
        schedule=lambda: s.edition_schedule if start_scheduler and s.scheduler else None,
        alive=lambda _row: runs.busy(db, EDITION_LOCK),
        run_now="/runs/editions/now",
        title="Editions",
        context=runs_context("fetches"),
        columns=[("Mail", "alerts")],
    )

    def mail_item(fields: dict) -> tuple[int, Any, str, str]:
        # a mail sent before the words were shared says vote=up or vote=down
        rating = fields.get("rating") or {"up": "good", "down": "bad"}.get(fields.get("vote", ""))
        if not fields.get("item", "").isdigit() or rating not in ("good", "bad"):
            raise HTTPException(404, "No such item.")
        item_id = int(fields["item"])
        row = db.one("SELECT title, day FROM items WHERE id = ?", item_id)
        if row is None:
            raise HTTPException(404, "No such item.")
        return item_id, row, f"/days/{row['day']}?item={item_id}" if row["day"] else "/", rating

    def mail_vote(fields: dict) -> tuple[str, str, str, dict[str, str]]:
        item_id, row, back, rating = mail_item(fields)
        said, state = votes.set_vote(db, item_id, rating)
        if said == "missing":
            raise HTTPException(404, "No such item.")
        if said != "saved":
            raise HTTPException(409, "This changed while it was being saved. Try again.")
        word = verdict.WORDS[rating][0]
        return word, f"{row['title']} is rated {word}.", back, state

    def mail_undo(fields: dict) -> tuple[str, str, str]:
        """Put back what this press replaced, only while nothing has changed since."""
        item_id, row, back, _ = mail_item(fields)
        try:
            # an Undo page opened before votes were words carries 1, 0 or -1
            was = {"1": "good", "0": "", "-1": "bad"}.get(fields["was"], fields["was"])
            version = int(fields["version"])
            said = votes.restore(
                db, item_id, was, fields.get("reasons", ""), fields.get("at", ""), version
            )
        except (KeyError, ValueError) as error:
            raise HTTPException(400, "This link is not one the app sent.") from error
        if said == "missing":
            raise HTTPException(404, "No such item.")
        if said != "saved":
            return "Not undone", f"{row['title']} has been voted on since.", back
        return "Undone", f"{row['title']} is as it was before the press.", back

    # the mail's "Open in Briefing" button; the phone app opens its links from 0.8.0 on
    mail.open_page(app, tpl, db=db, since="0.8.0")

    # Only for mails sent before 2026-12-16: remove after 2027-01-15, with ``letter.VOTE``.
    # A thumb pressed in the mail: a signed link, recorded only when a person opens it. Undo
    # carries what the press replaced and the version it left, so it undoes that press only.
    pages.mail_action(app, tpl, db=db, path=letter.VOTE, act=mail_vote, undo=mail_undo)

    def also(c: sqlite3.Connection, key: str, saved: bool) -> None:
        if not saved:
            archive.drop(c, key)
        elif s.archive_token:
            archive.queue(c, key)

    # "saved edition" is a mail kept as it was sent, so these are always "saved articles"
    bookmarks.page(
        app,
        tpl,
        db=db,
        items=lambda keys: copies.listed(db, keys),
        also=also,
        title="Saved articles",
        context=lambda _request: {
            "nav": "saved",
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
        },
    )
    fkreports.mount(
        app,
        tpl,
        build=lambda con: reports.build(con, tz),
        db=db,
        context=lambda _request: {
            "nav": "reports",
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
        },
    )
    pages.notifications_page(
        app,
        tpl,
        db=db,
        context=lambda _request: {
            "nav": "notifications",
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
        },
    )
    people.mount(
        app,
        tpl,
        db=db,
        common=s.common,
        default=True,  # everybody gets the mail until they turn it off
        context=lambda _request: {
            "nav": "settings",
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
        },
    )
    pages.run_now(app, start=lambda t: fetch.start(db, s, t), path="/runs/now", back="/runs")
    pages.run_now(
        app,
        start=lambda t: edition.start(db, s, t),
        path="/runs/editions/now",
        back="/runs/editions",
    )

    def gauges() -> dict:
        return {
            "last_edition_success_timestamp_seconds": EDITION.last_success(db, edition.DELIVERED),
            "sources_failing": db.one(
                "SELECT COUNT(*) AS n FROM sources WHERE enabled = 1 AND fail_count > 0"
            )["n"],
            "archive_oldest_unsent_timestamp_seconds": (
                archive.oldest(db) if s.archive_token else 0.0
            ),
            "items_total": db.one("SELECT COUNT(*) AS n FROM items")["n"],
        }

    metrics.mount(
        app,
        APP,
        s.common.version,
        lambda: FETCH.last_success(db, fetch.DELIVERED),
        gauges,
        what="Finish time of the last fetch in which at least one source was read.",
        last_success_name="last_fetch_success_timestamp_seconds",
        db=db,
        ledger=FETCH,
        schedule=s.fetch_schedule,
        tz=tz,
        lock=FETCH_LOCK,
        ledgers={"edition": (EDITION, EDITION_LOCK)},  # a failed build is in the metrics too
        sources=fetch.watch(db),
    )
    # api.mount adds the phone's device routes and the history of what was sent.
    api.mount(
        app,
        name=APP,
        version=s.common.version,
        db=db,
        ledger=FETCH,
        next_run=(
            (lambda: scheduler.next_time(s.fetch_schedule, tz))
            if start_scheduler and s.scheduler
            else None
        ),
        delivered=fetch.DELIVERED,
        items=ITEMS,
        alive=lambda _row: runs.busy(db, FETCH_LOCK),
        noun="fetch",
        doing="Fetching",
        plural="fetches",
        common=s.common,  # a crash the phone app reports is told
        sources=fetch.watch(db),
    )
    phone.mount(app, db, copier, tz)
    phone_setup.mount(app, db, check_source, reddit_ok)
    pages.errors(app, tpl, version=s.common.version)

    if start_scheduler and s.scheduler:
        start_jobs(db, s, copier)
    return app


def start_jobs(db: DB, s: Settings, copier: copies.Copier) -> None:
    """The schedules, and a catch-up for a run a restart cost. The edition is caught up only
    once today's own time has passed, so a start before it never builds today's early."""
    tz = s.common.timezone
    scheduler.start(s.fetch_schedule, tz, lambda: fetch.scheduled(db, s), "fetch")
    scheduler.start(s.edition_schedule, tz, lambda: edition.scheduled(db, s), "edition")
    scheduler.start("30 4 * * *", tz, lambda: copies.expire(db), "retention")

    def saved_pass() -> None:
        copier.open_saved()
        if s.archive_token:
            copies.queue_saved(db)
        archive.run(db, s.archive_token, APP, lambda key: copies.page(db, key))

    scheduler.start("*/5 * * * *", tz, saved_pass, "saved articles")

    def catch_up() -> None:
        if scheduler.missed(s.fetch_schedule, tz, FETCH.last_started(db, fetch.READS)):
            fetch.run(db, s, "start")
        if edition.catch_up_due(db, s):
            edition.run(db, s, "start")

    threading.Thread(target=catch_up, name="catch-up", daemon=True).start()
