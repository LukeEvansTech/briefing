"""The day as the mail and the Today page show it, and the mail itself.

Order: the lead story; "For your customers"; "Affects your kit" (when any); the picks by
section in the fixed order; a count of everything else. Every link
is an item's own stored address or a page of this app: nothing a model wrote is ever a link.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import re
from pathlib import Path
from typing import Any, Iterator

from fieldkit import design, editions, mail, notify, pages, people, reddit, runs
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
# what a feed adds around an entry's words: Hacker News's addresses and counts, a blog's footer
NOISE = re.compile(r"(?:Article|Comments) URL: https?://\S+|Points: \d+ # Comments: \d+")
FOOTER = re.compile(r"The post (?:(?!The post ).){1,300}? appeared first on (?:(?!\. ).){1,80}$")
ADDRESS = re.compile(r"https?://\S+|(?<!\S)/\w+/\S+")  # or a bare path: a Reddit crosspost's text
END = re.compile(r"(?<![.!?])([.!?]+)[\"'\u201d\u2019)\]]*(?=\s|$)")
# a full stop after one of these (or after an initial, as in "U.S.", or the number that starts a
# list) does not end a sentence; looked for in the few characters before the stop
SHORT = re.compile(
    r"(?:(?<!-)\b[A-Za-z]|(?:^|[.!?:]\s)\d{1,2}|\b(?:Mr|Mrs|Ms|Dr|Prof|St|Sr|Jr|vs|etc|Inc|Ltd|Co|Corp"
    r"|Bros|No|approx|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec))\.$"
)
SHORT_SPAN = 12
CUT = re.compile(r"(?:\u2026|\.{3})\W{0,9}(?:(?:read more|continue reading)\W{0,9})?$", re.I)
LINE_MAX = 300

ITEM_SQL = (
    "SELECT i.*, s.title AS source_title,"
    " (SELECT COUNT(*) FROM items o WHERE o.day = i.day AND o.story = i.story"
    "  AND o.id != i.id) AS others"
    " FROM items i JOIN sources s ON s.id = i.source_id"
)


def words(line: str) -> str:
    """``line``, or nothing when it only holds addresses."""
    return line if re.search(r"\w", ADDRESS.sub("", line)) else ""


def says(line: str | None) -> str:
    """``line`` without what its feed added, or nothing when only an address is left: a picture
    post's text is its picture's link, which says nothing and is never shown as a summary."""
    return words(" ".join(NOISE.sub(" ", line or "").split()))


def ends(text: str) -> Iterator[int]:
    """Where each sentence of ``text`` ends."""
    for m in END.finditer(text):
        if not m[1].startswith("..") and not SHORT.search(
            text[max(0, m.end(1) - SHORT_SPAN) : m.end(1)]
        ):
            yield m.end()


def whole(text: str | None, cap: int) -> tuple[str, bool]:
    """(a feed's own words, whether they are all there): a feed that cuts its text short ends it
    with an ellipsis, and what follows the last whole sentence is then never shown."""
    text = says(FOOTER.sub("", says(text)))
    short = CUT.search(text)
    return (text[: short.start()] if short else text), not short and len(text) <= cap


def first_sentence(text: str | None) -> str:
    """The first sentence of a feed's text, or nothing when it has none that ends cleanly."""
    text, complete = whole(text, LINE_MAX)
    end = next(ends(text), len(text) if complete else 0)
    return words(text[:end]) if end <= LINE_MAX else ""


def _item(r: Any) -> dict:
    d = dict(r)
    d["when"] = d["published"] or d["fetched"]
    d["section_label"] = LABELS.get(d["section"] or "other", LABELS["other"])
    d["summary"] = says(d["summary"])
    d["line"] = d["summary"] or says(d["why"]) or first_sentence(d["text"])
    return d


def flag(item: dict) -> str:
    """The word on a kit story the sort model called urgent."""
    if not item["urgent"]:
        return ""
    return "Alerted" if item["alerted"] else "Would have alerted"


def once(rows: list[dict], seen: set[str], cap: int | None = None, per: str = "") -> list[dict]:
    """One item per story on the whole page, in the first group it fits; ``seen`` is the
    stories shown so far."""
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


def beside(
    lead: dict | None, picks: list[dict], rows: list[dict], seen: set[str]
) -> tuple[list[dict], list[dict]]:
    """The customer stories and the kit stories the page shows, from the day's ``rows``. The
    edition asks this too, before the day is saved, to summarise the ones that are no pick."""
    by_story = {p["story"] or f"#{p['id']}": p for p in picks}
    rows = sorted(
        rows, key=lambda r: (r["pick"], r["published"] or r["fetched"], r["id"]), reverse=True
    )

    def shown_as(tag: str, urgent: bool = False) -> list[dict]:
        """Tagged reports, each shown as its story's pick when the story has one (a tag found
        on any report of the story is the pick's too), picked stories first."""
        out: list[tuple[int, int, int, dict]] = []
        # an alerted report's tag is the one its pick takes, then an urgent one's
        for r in (sorted(rows, key=lambda r: (not r["alerted"], -r["urgent"])) if urgent else rows):
            if r[tag] is None:
                continue
            item = by_story.get(r["story"] or f"#{r['id']}") or r
            # Point back to the report supplying each badge so a saved pick can
            # recover it without retaining a deleted source's text.
            if not item[tag]:
                item[tag] = r[tag]
                item.setdefault("inherited", {})[tag] = r["id"]
            if r["urgent"] and not item["urgent"]:
                item["urgent"] = 1
                item.setdefault("inherited", {})["urgent"] = r["id"]
            if r["alerted"] and not item["alerted"]:
                item["alerted"] = r["alerted"]
                item.setdefault("inherited", {})["alerted"] = r["id"]
            # the one an alert told of stands for its kit entry, then an urgent one
            weight = 2 if r["alerted"] else r["urgent"]
            out.append((-(weight if urgent else 0), -item["pick"], len(out), item))
        return [x[-1] for x in sorted(out, key=lambda x: x[:3])]

    if lead:
        once([lead], seen)
    customers = once(shown_as("customer"), seen, CUSTOMERS_MAX)
    return customers, once(shown_as("kit", urgent=True), seen, KIT_MAX, "kit")


def distinct(item: dict, others: list[dict]) -> list[dict]:
    """The other reports of a story, one per source name and none from the story's own."""
    seen = {item.get("source_title")}
    kept = []
    for o in others:
        if o["source_title"] not in seen:
            seen.add(o["source_title"])
            kept.append(o)
    return kept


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
    tagged = db.all(
        f"{ITEM_SQL} WHERE i.day = ? AND (i.customer IS NOT NULL OR i.kit IS NOT NULL)", day
    )
    seen: set[str] = set()
    customers, kit = beside(lead, picks, [_item(r) for r in tagged], seen)
    order = {slug: n for n, slug in enumerate(SLUGS)}
    sections = []
    rest = once([p for p in picks if not p["lead"]], seen)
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
        i["also"] = distinct(
            i, [o for o in reports.get(i["story"] or "", []) if o["id"] != i["id"]]
        )
        i["others"] = len(i["also"])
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


def _save_mail(db: DB, page: dict) -> int:
    """Keep only references. A deleted source must take its stories and URLs with it."""
    day = page["day"]
    groups = [
        ("lead", [page["lead"]] if page["lead"] else []),
        ("customers", page["customers"]),
        ("kit", page["kit"]),
        *((f"section/{slug}", items) for slug, _, items in page["sections"]),
    ]
    selection = [
        {
            "id": item["id"],
            "day": day,
            "group": group,
            "inherited": item.get("inherited", {}),
            "also": [o["id"] for o in item.get("also", [])],
        }
        for group, items in groups
        for item in items
    ]
    row = db.one("SELECT mail_state, mail_edition FROM days WHERE day = ?", day)
    retry = (
        row["mail_edition"]
        if row and mail.outcome(row["mail_state"]) == mail.Outcome.REJECTED
        else None
    )
    return editions.save(db, selection, retry=retry)


def saved_mail(db: DB, key: str) -> dict | None:
    """The original order and groups, with the current stories and votes.

    Item IDs are never reused. In particular, rebuilding a day cannot put a different
    story at the address in an old message. Only actual mail attempts have entries.
    """
    saved = editions.read(
        db,
        key,
        ITEM_SQL + " JOIN json_each(?) e ON i.id = json_extract(e.value, '$.id') ORDER BY e.key",
    )
    if not saved or not saved.selection:
        return None
    refs = {ref["id"]: ref for ref in saved.selection}
    # badges can come from a report not linked, so load those reports too
    also = [o for ref in saved.selection for o in [*ref["also"], *ref["inherited"].values()]]
    reports = (
        {
            r["id"]: dict(r)
            for r in db.all(
                "SELECT i.id, i.url, i.kit, i.customer, i.urgent, i.alerted, s.title AS source_title FROM items i"
                " JOIN sources s ON s.id = i.source_id WHERE i.id IN (SELECT value FROM json_each(?))",
                json.dumps(also),
            )
        }
        if also
        else {}
    )
    groups: dict[str, list] = {}
    for row in saved.rows:
        story = _item(row)
        ref = refs[row["id"]]
        story["lead"] = ref["group"] == "lead"
        for tag, source in ref["inherited"].items():
            if source in reports:
                story[tag] = reports[source][tag]
        story["also"] = distinct(story, [reports[o] for o in ref["also"] if o in reports])
        story["others"] = len(story["also"])
        story["small"] = small(story.get("image"))
        groups.setdefault(ref["group"], []).append(story)
    notice = ""
    if saved.missing:
        verb = "is" if saved.missing == 1 else "are"
        notice = f"{pages.count(saved.missing, 'story', 'stories')} from this email {verb} no longer available."
    return {
        "day": saved.selection[0]["day"],
        "notice": notice,
        "lead": groups.pop("lead", [None])[0],
        "customers": groups.pop("customers", []),
        "kit": groups.pop("kit", []),
        "sections": [
            (slug, LABELS.get(slug, LABELS["other"]), items)
            for group, items in groups.items()
            if (slug := group.removeprefix("section/"))
        ],
        "rest": 0,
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


VOTE = "/mail/vote"  # the route a thumb in a mail sent before 2026-12-16 opens (web.py)


def render(
    s: Settings, page: dict, photos: mail.Photos | None = None, db: DB | None = None
) -> tuple[str, str, str]:
    """(subject, html, text) of the day's mail; its pictures are added to ``photos``. Given
    ``db``, a Reddit address opens in the chosen Reddit client."""
    photos = photos or mail.Photos("briefing")
    chosen = reddit.client(db) if db is not None else None  # read once for the whole mail
    shown = [page["lead"]] if page["lead"] else []
    shown.extend(page["customers"])
    shown.extend(page["kit"])
    shown.extend(m for _, _, ms in page["sections"] for m in ms)
    for i in shown:
        photos.add(str(i["id"]), i.get("image"))
        if db is not None:
            # a Reddit address goes by this app's opening page when a client is chosen
            for o in [i, *(i.get("also") or [])]:
                o["url"] = reddit.link(db, s.common, o["url"], chosen)
    lead = page["lead"]
    subject = f"Briefing: {lead['title']}" if lead else f"Briefing: {page['day']}"
    when = dt.date.fromisoformat(page["day"])
    phone = f"days/{page['day']}"
    here = f"/?day={page['day']}"
    if "edition" in page:
        phone = f"editions/{page['edition']}"
        here = f"/{phone}"
    ctx = {
        **page,
        "d": design.mail(IDENTITY),
        "photos": photos,
        "flag": flag,
        "subject": subject,
        "date": f"{when:%a} {when.day} {when:%b %Y}",
        "open_link": mail.open_link(s.common, here, phone),
    }
    # The key belongs to the saved selection. A day can be rebuilt after this send.
    saved = ctx.pop("edition", None)
    html = mail.render(
        ENV.get_template("mail.html"),
        count=len(shown),
        edition=s.common.link(here) if saved is not None else "",
        **ctx,
    )
    lines = [subject, f"Open in Briefing: {ctx['open_link']}", ""]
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
    lines.append(f"{page['rest']} more on the day page.")
    return subject, html, "\n".join(lines)


def empty(page: dict) -> bool:
    """Whether a day shows no story at all: no lead, no customer or kit story, no section."""
    return not (page["lead"] or page["customers"] or page["kit"] or page["sections"])


UNCONFIRMED = "failed: delivery unconfirmed"


def deliver(db: DB, s: Settings, day: str, send: Any = mail.send) -> str:
    """Mail the day; its state (``sent``, ``off``, ``failed: ...`` or nothing to send),
    recorded on the day."""
    page = content(db, day)
    c = people.addressed(db, s.common)  # whoever opted in, as of now
    if empty(page):  # a day with only customer or kit stories is still mailed, with no lead
        state = NOTHING
    elif not c.mail_on:
        state = "off"
    else:
        photos = mail.Photos("briefing")
        page["edition"] = _save_mail(db, page)
        subject, html, text = render(s, page, photos, db)
        # A crash after the relay accepted the message must not trigger a second send.
        db.run(
            "UPDATE days SET mail_state = ?, mail_edition = ? WHERE day = ?",
            UNCONFIRMED,
            page["edition"],
            day,
        )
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
        notify.keep(
            db, subject, "", state, link=c.link(f"/editions/{page['edition']}")
        )  # in the history too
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
