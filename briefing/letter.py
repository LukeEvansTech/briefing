"""The day as the mail and the Today page show it, and the mail itself.

Order: the lead story; "For your customers"; "Affects your kit" (when any); the picks by
section in the fixed order; a link to the day page with a count of everything else. Every link
is an item's own stored address or a page of this app: nothing a model wrote is ever a link.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import re
from pathlib import Path
from typing import Any

from fieldkit import design, mail, notify, reddit, runs, verdict
from fieldkit.db import DB
from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image

from .config import LABELS, SLUGS, Settings

IDENTITY = "briefing"  # the row in fieldkit's identities.json; one place to change it
NOTHING = "nothing to send: no new items"
CUSTOMERS_MAX = 8
KIT_MAX = 6
ENV = Environment(
    loader=FileSystemLoader([Path(__file__).parent / "templates", design.PATH]),
    autoescape=select_autoescape(["html"]),
)
FIRST = re.compile(r"(.+?[.!?])(\s|$)")

ITEM_SQL = (
    "SELECT i.*, s.title AS source_title,"
    " (SELECT COUNT(*) FROM items o WHERE o.day = i.day AND o.story = i.story"
    "  AND o.id != i.id) AS others"
    " FROM items i JOIN sources s ON s.id = i.source_id"
)


def says(line: str | None) -> str:
    """``line``, or nothing when it is only an address: a picture post's text is its picture's
    link, which says nothing and is never shown as a summary."""
    line = line or ""
    return line if re.sub(r"https?://\S+", "", line).strip(" .:-") else ""


def first_sentence(text: str) -> str:
    m = FIRST.match(text or "")
    return says((m.group(1) if m else (text or ""))[:300])


def _item(r: Any) -> dict:
    d = dict(r)
    d["when"] = d["published"] or d["fetched"]
    d["section_label"] = LABELS.get(d["section"] or "other", LABELS["other"])
    d["line"] = says(d["summary"]) or says(d["why"]) or first_sentence(d["text"])
    return d


def content(db: DB, day: str) -> dict:
    """Everything the mail and the Today page draw for one day."""
    picks = [
        _item(r)
        for r in db.all(
            f"{ITEM_SQL} WHERE i.day = ? AND i.pick = 1 ORDER BY i.rank DESC, i.id", day
        )
    ]
    lead = next((p for p in picks if p["lead"]), None)
    if lead is None and picks:  # the lead's source was deleted: the best pick left leads
        lead = picks[0]
        lead["lead"] = 1
    seen: set[str] = set()  # one item per story on the whole page, in the first group it fits

    def once(rows: list[dict], cap: int | None = None, per: str = "") -> list[dict]:
        out: list[dict] = []
        for r in rows:
            if cap is not None and len(out) >= cap:
                break  # what does not fit here stays free for a later group
            key = r["story"] or f"#{r['id']}"
            if per and any(o[per] == r[per] for o in out):
                continue  # one entry a product: three releases of it are one line too many
            if key not in seen:
                seen.add(key)
                out.append(r)
        return out

    by_story = {p["story"] or f"#{p['id']}": p for p in picks}

    def shown_as(rows: list[Any], tag: str, urgent: bool = False) -> list[dict]:
        """Tagged reports, each shown as its story's pick when the story has one (a tag found
        on any report of the story is the pick's too), picked stories first."""
        out: list[tuple[int, int, int, dict]] = []
        for r in rows:
            item = by_story.get(r["story"] or f"#{r['id']}") or _item(r)
            item[tag] = item[tag] or r[tag]
            item["urgent"] = max(item["urgent"], r["urgent"])  # urgent if any report says so
            out.append((-(r["urgent"] if urgent else 0), -item["pick"], len(out), item))
        return [x[-1] for x in sorted(out, key=lambda x: x[:3])]

    if lead:
        once([lead])
    customers = once(
        shown_as(
            db.all(
                f"{ITEM_SQL} WHERE i.day = ? AND i.customer IS NOT NULL"
                " ORDER BY i.pick DESC, COALESCE(i.published, i.fetched) DESC, i.id DESC",
                day,
            ),
            "customer",
        ),
        CUSTOMERS_MAX,
    )
    kit = once(
        shown_as(
            db.all(
                f"{ITEM_SQL} WHERE i.day = ? AND i.kit IS NOT NULL ORDER BY i.urgent DESC,"
                " i.pick DESC, COALESCE(i.published, i.fetched) DESC, i.id DESC",
                day,
            ),
            "kit",
            urgent=True,
        ),
        KIT_MAX,
        "kit",
    )
    order = {slug: n for n, slug in enumerate(SLUGS)}
    sections = []
    rest = once([p for p in picks if not p["lead"]])
    for slug in SLUGS:
        members = [p for p in rest if (p["section"] or "other") == slug]
        if members:
            sections.append((slug, LABELS[slug], members))
    shown = len(customers) + len(kit) + len(rest) + (1 if lead else 0)
    reports: dict[str, list[dict]] = {}
    for r in db.all(
        "SELECT i.id, i.story, i.url, s.title AS source_title FROM items i"
        " JOIN sources s ON s.id = i.source_id WHERE i.day = ? AND i.story IS NOT NULL"
        " ORDER BY s.title COLLATE NOCASE, i.id",
        day,
    ):
        reports.setdefault(r["story"], []).append(dict(r))
    for i in ([lead] if lead else []) + customers + kit + rest:
        # the other reports of the story, as stored links with their source's name
        i["also"] = [o for o in reports.get(i["story"] or "", []) if o["id"] != i["id"]]
        i["small"] = small(i.get("image"))
    total = db.one("SELECT COUNT(*) AS n FROM items WHERE day = ?", day)["n"]
    return {
        "day": day,
        "lead": lead,
        "customers": customers,
        "kit": kit,
        "sections": sorted(sections, key=lambda s: order[s[0]]),
        "rest": total - shown,
        "total": total,
    }


WIDE = 1200  # a stored picture's longest side: the mail's 558px column on a 2x screen
SMALL = 400  # narrower than this, a picture is shown at its own size, never stretched


def small(jpeg: bytes | None) -> int:
    """The width of a stored picture too narrow to fill the column, or 0 for any other."""
    try:
        width = Image.open(io.BytesIO(jpeg)).size[0] if jpeg else 0
    except (OSError, ValueError):
        return 0
    return width if width < SMALL else 0


VOTE = "/mail/vote"  # the route a thumb pressed in the mail opens (web.py)


def render(
    s: Settings, page: dict, photos: mail.Photos | None = None, db: DB | None = None
) -> tuple[str, str, str]:
    """(subject, html, text) of the day's mail; its pictures are added to ``photos``. Given
    ``db``, each story has Good and Bad to press in the mail (signed links) and a Reddit address
    opens in the chosen Reddit client."""
    photos = photos or mail.Photos("briefing")
    shown = [page["lead"]] if page["lead"] else []
    for i in (
        shown + page["customers"] + page["kit"] + [m for _, _, ms in page["sections"] for m in ms]
    ):
        photos.add(str(i["id"]), i.get("image"))
        if db is not None:
            i["choices"] = verdict.mail(db, s.common, VOTE, item=i["id"])
            # a Reddit address goes by this app's opening page when a client is chosen
            for o in [i, *(i.get("also") or [])]:
                o["url"] = reddit.link(db, s.common, o["url"])
    lead = page["lead"]
    subject = f"Briefing: {lead['title']}" if lead else f"Briefing: {page['day']}"
    when = dt.date.fromisoformat(page["day"])
    ctx = {
        **page,
        "d": design.mail(IDENTITY),
        "photos": photos,
        "subject": subject,
        "date": f"{when:%a} {when.day} {when:%b %Y}",
        "day_link": s.common.link(f"/days/{page['day']}"),
        "today_link": s.common.link(f"/?day={page['day']}"),  # this edition as mailed, to vote on
    }
    html = ENV.get_template("mail.html").render(**ctx)
    lines = [subject, f"Open today's edition: {ctx['today_link']}", ""]
    if lead:
        lines += ["Lead story", f"{lead['title']}  {lead['url']}", lead["line"], ""]
    for title, group in (
        ("For your customers", page["customers"]),
        ("Affects your kit", page["kit"]),
    ):
        if group:
            lines.append(title)
            lines += [f"- {i['title']}  {i['url']}" for i in group]
            lines.append("")
    for _, label, members in page["sections"]:
        lines.append(label)
        lines += [f"- {i['title']}  {i['url']}" for i in members]
        lines.append("")
    lines.append(f"{page['rest']} more on the day page: {ctx['day_link']}")
    return subject, html, "\n".join(lines)


def problem(db: DB, s: Settings, what: str, key: str, path: str, error: Exception) -> str:
    """Tell the owner a run crashed, at once: the cluster's alert on the age of the last success
    is the net under it. The error's name only: its message may quote a feed or a page."""
    c = s.common
    return notify.send(
        c.apprise_urls,
        f"Problem: {what}",
        type(error).__name__,
        c.link(path),
        "Open the runs",
        db=db,
        common=c,
        collapse=key,
    )


def empty(page: dict) -> bool:
    """Whether a day shows no story at all: no lead, no customer or kit story, no section."""
    return not (page["lead"] or page["customers"] or page["kit"] or page["sections"])


def deliver(db: DB, s: Settings, day: str, send: Any = mail.send) -> str:
    """Mail the day; its state (``sent``, ``off``, ``failed: ...`` or nothing to send),
    recorded on the day."""
    page = content(db, day)
    if empty(page):  # a day with only customer or kit stories is still mailed, with no lead
        state = NOTHING
    elif not s.common.mail_on:
        state = "off"
    else:
        c = s.common
        photos = mail.Photos("briefing")
        subject, html, text = render(s, page, photos, db)
        state = send(
            c.smtp_host,
            c.smtp_port,
            c.mail_from,
            c.mail_to,
            subject,
            html,
            text,
            photos,
            "Briefing",
        )
        notify.keep(db, subject, "", state, link=c.link(f"/?day={day}"))  # in the history too
    db.run(
        "UPDATE days SET mail_state = ?,"
        " mailed_at = CASE WHEN ? = 'sent' THEN ? ELSE mailed_at END WHERE day = ?",
        state,
        state,
        runs.now(),
        day,
    )
    return state


def counts(row: Any) -> dict:
    try:
        found = json.loads(row["counts"])
    except (TypeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}
