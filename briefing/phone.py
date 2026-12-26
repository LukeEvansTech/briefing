"""The phone app's own routes under ``/api/v1``: the newest edition as the Today page shows
it, a day's whole list, the search, a story's article, the vote, and what to keep for no signal. Shapes follow ``fieldkit.api``; the words (group titles,
the day, the tag) are sent ready to show, so the phone copies no rule."""

from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Body, Request, Response
from fieldkit import api, guard, images, pages
from fieldkit.db import DB

from . import copies, letter, view, votes
from .config import SECTIONS


def _vote(row: Any) -> dict:
    """What a vote changes on an item: enough for the phone to redraw its buttons."""
    reasons = [r for r in row["reasons"].split(",") if r]
    return {
        "id": row["id"],
        "vote": votes.NUMBER.get(row["vote"], 0),  # the phone is sent 1, -1 or 0
        "reasons": reasons,
        "reasons_line": ", ".join(reasons) or None,  # why it is down, ready to show
        "version": row["version"],
    }


def _item(i: dict, tag: str = "") -> dict:
    also = [{"source": o["source_title"], "url": o["url"]} for o in i.get("also") or []]
    about = " · ".join(x for x in dict.fromkeys((i["kit"], i["customer"])) if x)
    others = "also " + ", ".join(o["source"] for o in also) if also else ""
    return {
        **_vote(i),
        "title": i["title"],
        "url": i["url"],
        "source": i["source_title"],
        "at": api.iso(i["when"]),
        "line": i["line"] or None,
        "why": (i["why"] or None) if i["summary"] else None,  # the line already is the why
        "about": about or None,
        # what follows the source and the time on the story's byline
        "more": " · ".join(x for x in (about, others) if x) or None,
        "tag": tag or None,
        # a pick's picture, as the mail carries it
        "picture": (
            f"{api.PREFIX}/items/{i['id']}/picture"
            if i.get("image") and not i.get("small")
            else None
        ),
        "lead": bool(i.get("lead")),
        "also": also,
    }


def _listed(i: dict) -> dict:
    """An item of a list, with the edition it is in."""
    item, day = _item({**i, "small": letter.small(i["image"])}), i["day"]
    others = f"also reported by {i['others']}" if i["others"] else ""
    return {
        **item,
        "more": " · ".join(x for x in (item["more"], others) if x) or None,
        "day": day,
        "day_title": pages.day(day) if day else None,
    }


def _reason_words() -> list[dict]:
    return [{"key": r, "word": r.capitalize()} for r in votes.REASONS]


def _choices(pairs: list[tuple[str, str]]) -> list[dict]:
    """What a filter may be set to: the value to send and the words to show."""
    return [{"value": value, "label": label} for value, label in pairs]


def _paged(items: list[dict], pg: Any, asked: int) -> dict:
    """``api.paged`` from a web page's pager, which shows its last page for one past the end, with
    the reasons a thumbs down may carry."""
    page = api.paged(items if asked == pg.page else [], asked, pg.total, pg.per_page)
    return {**page, "reason_words": _reason_words()}


def today(db: DB, day: str = "") -> dict:
    """The edition of ``day``, or the newest, grouped as the Today page groups it."""
    row = view.edition(db, day)
    if row is None:
        return {
            "day": None,
            "title": None,
            "note": None,
            "footer": None,
            "reasons": [],
            "reason_words": [],
            "groups": [],
            "rest": 0,
        }
    page = letter.content(db, row["day"])
    return _edition(page, row["mail_state"] or "not mailed")


def _edition(page: dict, note: str) -> dict:
    groups = [
        ("Lead story", [_item(page["lead"])] if page["lead"] else []),
        ("For your customers", [_item(i) for i in page["customers"]]),
        (
            "Affects your kit",
            [_item(i, letter.flag(i)) for i in page["kit"]],
        ),
        *((label, [_item(i) for i in members]) for _, label, members in page["sections"]),
    ]
    title, rest = pages.day(page["day"]), page["rest"]
    more = f"{pages.count(rest, 'more item', 'more items')}" if rest else ""
    return {
        "day": page["day"],
        "title": title,
        "note": note,
        "footer": " · ".join(x for x in (title, note, more) if x),
        "reasons": list(votes.REASONS),
        "reason_words": _reason_words(),
        "groups": [{"title": t, "items": items} for t, items in groups if items],
        "rest": page["rest"],
    }


def _voted(db: DB, item_id: int, said: str, seen: int) -> dict:
    """The answer to a vote: the item's vote as it stands, or why nothing was written."""
    row = db.one("SELECT id, vote, reasons, version FROM items WHERE id = ?", item_id)
    if said == "missing" or row is None:
        raise api.Problem(404, "No such item.")
    if said == "stale":
        api.check_seen(seen, row["version"])
        raise api.Problem(
            409, "This has changed since it was loaded. Reload it.", current=row["version"]
        )
    return _vote(row)


def mount(app: Any, db: DB, copier: copies.Copier, tz: str) -> None:
    @app.get(f"{api.PREFIX}/today")
    def _today(day: str = "") -> dict:
        return today(db, day)

    @app.get(f"{api.PREFIX}/editions/{{key}}")
    def _email(key: str) -> dict:
        page = letter.saved_mail(db, key)
        if page is None:
            raise api.Problem(404, "This email edition is unavailable.")
        return _edition(page, page["notice"])

    @app.get(f"{api.PREFIX}/days/{{day}}")
    def _day(day: str, request: Request) -> dict:
        """Every item of a day, as its page lists them: the same filters, in the page's order,
        each with the title of the group it stands in."""
        row = db.one("SELECT day, mail_state FROM days WHERE day = ?", day)
        if row is None:
            raise api.Problem(404, "No edition for that day.")
        asked = api.page_number(request)
        found = view.day_items(db, day, request.query_params, asked)
        items = [
            {**_listed(i), "group": label} for label, members in found["groups"] for i in members
        ]
        return {
            **_paged(items, found["pg"], asked),
            "title": pages.day(day),
            "note": row["mail_state"] or "not mailed",
            "sections": _choices(SECTIONS),
            "sources": _choices(found["sources"]),
        }

    @app.get(f"{api.PREFIX}/search")
    def _search(request: Request, q: str = "") -> dict:
        """Every stored item holding the words typed, as the Search page finds them."""
        asked = api.page_number(request)
        found = view.search(db, q, asked)
        return _paged([_listed(i) for i in found["items"]], found["pg"], asked)

    @app.get(f"{api.PREFIX}/items/{{item_id}}/picture")
    def _picture(item_id: int, request: Request) -> Response:
        row = db.one("SELECT image FROM items WHERE id = ?", item_id)
        if row is None or not row["image"]:
            raise api.Problem(404, "No picture for this item.")
        # the stored JPEG, kept a day and then checked by its ETag (a 304 carries no bytes)
        return images.response(request, bytes(row["image"]), max_age=86400)

    @app.get(f"{api.PREFIX}/items/{{item_id}}/article")
    def _article(item_id: int, request: Request) -> dict:
        """The story to read. While ``waiting`` says something, ask again in a moment."""
        found = copies.view(db, copier if guard.opened_by_person(request) else None, item_id)
        if found is None:
            raise api.Problem(404, "This story is no longer here.")
        return {
            **found,
            "at": api.iso(found["at"]),
            "rating": _vote(found["rating"]),
            "reason_words": _reason_words(),
        }

    @app.get(f"{api.PREFIX}/items/{{item_id}}/pictures/{{name}}")
    def _article_picture(item_id: int, name: str, request: Request) -> Response:
        row = db.one(
            "SELECT jpeg FROM article_pictures WHERE item_id = ? AND name = ?", item_id, name
        )
        if row is None:
            raise api.Problem(404, "No picture of that name.")
        return images.response(request, bytes(row["jpeg"]), immutable=True)

    @app.put(f"{api.PREFIX}/items/{{item_id}}/vote")
    def _press(item_id: int, body: dict = Body(...)) -> dict:
        """One press, as on the page: ``{"vote": "up" | "down", "reason": ..., "seen": n}``."""
        way, reason, seen = body.get("vote"), body.get("reason") or "", body.get("seen")
        if way not in ("up", "down") or isinstance(seen, bool) or not isinstance(seen, int):
            raise api.Problem(422, 'Send "vote" as up or down and "seen" as the item\'s version.')
        if reason and (way != "down" or reason not in votes.REASONS):
            raise api.Problem(
                422, f"A reason goes with down and is one of: {', '.join(votes.REASONS)}"
            )
        said = votes.vote(db, item_id, "good" if way == "up" else "bad", seen, reason)
        return _voted(db, item_id, said, seen)

    @app.put(f"{api.PREFIX}/items/{{item_id}}/rating")
    def _rate(item_id: int, body: dict = Body(...)) -> dict:
        """The vote as it should be: ``{"vote": 1 | 0 | -1, "reasons": [...], "seen": n}``. For a
        phone that sends it late: the same one again changes nothing."""
        number, reasons, seen = body.get("vote"), body.get("reasons"), body.get("seen")
        word = {n: w for w, n in votes.NUMBER.items()} | {0: ""}
        if isinstance(number, bool) or not isinstance(number, int) or number not in word:
            raise api.Problem(422, 'Send "vote" as 1, 0 or -1.')
        if isinstance(seen, bool) or not isinstance(seen, int):
            raise api.Problem(422, 'Send "seen" as the item\'s version.')
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            raise api.Problem(422, 'Send "reasons" as a list.')
        try:
            said = votes.want(db, item_id, word[number], reasons, seen)
        except ValueError:
            raise api.Problem(
                422, f"Reasons go with -1 and are among: {', '.join(votes.REASONS)}"
            ) from None
        return _voted(db, item_id, said, seen)

    @app.get(f"{api.PREFIX}/recent")
    def _recent() -> dict:
        """What to keep for reading with no signal: the editions of the days a copy is kept, the
        copies there are, and what is saved. An entry whose ``version`` changed is read again."""
        since = dt.datetime.now(ZoneInfo(tz)).date() - dt.timedelta(days=copies.DAYS)
        return {
            "editions": view.recent(db, since.isoformat()),
            "articles": copies.kept(db, saved=False),
            "saved": copies.kept(db, saved=True),
            # Includes removals, and re-saving the same article at the top of the list.
            "saved_at": db.one("SELECT MAX(at) FROM fk_bookmarks")[0],
        }
