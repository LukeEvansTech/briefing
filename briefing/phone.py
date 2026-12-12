"""The phone app's own routes under ``/api/v1``: the newest edition as the Today page shows
it, and the vote. Shapes follow ``fieldkit.api``; the words (group titles, the day, the tag)
are sent ready to show, so the phone copies no rule."""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import Body, Response
from fieldkit import api
from fieldkit.db import DB

from . import letter, view, votes


def _dayname(day: str) -> str:
    d = dt.date.fromisoformat(day)
    return f"{d:%a} {d.day} {d:%b %Y}"


def _vote(row: Any) -> dict:
    """What a vote changes on an item: enough for the phone to redraw its buttons."""
    return {
        "id": row["id"],
        "vote": row["vote"],
        "reasons": [r for r in row["reasons"].split(",") if r],
        "version": row["version"],
    }


def _item(i: dict, tag: str = "") -> dict:
    return {
        **_vote(i),
        "title": i["title"],
        "url": i["url"],
        "source": i["source_title"],
        "at": api.iso(i["when"]),
        "line": i["line"] or None,
        "why": (i["why"] or None) if i["summary"] else None,  # the line already is the why
        "about": " · ".join(x for x in (i["kit"], i["customer"]) if x) or None,
        "tag": tag or None,
        # a pick's picture, as the mail carries it: wide for the lead, a thumbnail for the rest
        "picture": f"{api.PREFIX}/items/{i['id']}/picture" if i.get("image") else None,
        "lead": bool(i.get("lead")),
        "also": [{"source": o["source_title"], "url": o["url"]} for o in i.get("also") or []],
    }


def today(db: DB) -> dict:
    """The newest edition that has items, grouped as the Today page groups it."""
    newest = db.one(f"SELECT * FROM days d WHERE {view.HAS_ITEMS} ORDER BY day DESC LIMIT 1")
    if newest is None:
        return {"day": None, "title": None, "note": None, "reasons": [], "groups": [], "rest": 0}
    page = letter.content(db, newest["day"])
    groups = [
        ("Lead story", [_item(page["lead"])] if page["lead"] else []),
        ("For your customers", [_item(i) for i in page["customers"]]),
        (
            "Affects your kit",
            [_item(i, "Would have alerted" if i["urgent"] else "") for i in page["kit"]],
        ),
        *((label, [_item(i) for i in members]) for _, label, members in page["sections"]),
    ]
    return {
        "day": newest["day"],
        "title": _dayname(newest["day"]),
        "note": newest["mail_state"] or "not mailed",
        "reasons": list(votes.REASONS),
        "groups": [{"title": t, "items": items} for t, items in groups if items],
        "rest": page["rest"],
    }


def mount(app: Any, db: DB) -> None:
    @app.get(f"{api.PREFIX}/today")
    def _today() -> dict:
        return today(db)

    @app.get(f"{api.PREFIX}/items/{{item_id}}/picture")
    def _picture(item_id: int) -> Response:
        row = db.one("SELECT image FROM items WHERE id = ?", item_id)
        if row is None or not row["image"]:
            raise api.Problem(404, "No picture for this item.")
        return Response(  # the stored JPEG; private: it sits behind the sign-in
            row["image"],
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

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
        said = votes.vote(db, item_id, 1 if way == "up" else -1, seen, reason)
        row = db.one("SELECT id, vote, reasons, version FROM items WHERE id = ?", item_id)
        if said == "missing" or row is None:
            raise api.Problem(404, "No such item.")
        if said == "stale":
            api.check_seen(seen, row["version"])
            raise api.Problem(
                409, "This has changed since it was loaded. Reload it.", current=row["version"]
            )
        return _vote(row)
