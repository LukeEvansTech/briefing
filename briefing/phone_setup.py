"""The Sources and Profile pages for the phone app, under ``/api/v1``. What can be changed is sent
as a form, with its words, and its write carries the version the form was drawn from (``seen``),
as the pages' forms do. The rules are the pages' own: ``sources.py`` and ``db.save_text``."""

from __future__ import annotations

from typing import Annotated, Any, Callable

from fastapi import Body, Path, Request
from fieldkit import api, pages
from fieldkit.db import DB

from . import db as store
from . import sources, view
from .config import SECTIONS

STALE = "This has changed since it was loaded. Check it and save again."
STALE_TEXT = (
    "This has changed since it was loaded. What is saved now is under your text: add what is"
    " missing, then save again."
)


def _field(name: str, label: str, kind: str = "text", value: str = "", **more: Any) -> dict:
    return {"name": name, "label": label, "kind": kind, "value": value, "required": True, **more}


def _form(title: str, fields: list[dict], submit: str = "Save", seen: int | None = None) -> dict:
    return {
        "title": title,
        "groups": [{"title": None, "note": None, "fields": fields}],
        "submit_label": submit,
        "seen": None if seen is None else str(seen),
    }


def _section(value: str) -> dict:
    choices = [{"value": slug, "label": label} for slug, label in SECTIONS]
    return _field("section", "Section", "choice", value, choices=choices)


def _source_form(s: Any) -> dict:
    limit = "Top posts a day" if s["kind"] == "reddit" else "Limit"
    reading = _field("enabled", "Read this source", "check", "on" if s["enabled"] else "")
    return _form(
        s["title"],
        [
            {**reading, "required": False},
            _section(s["section"]),
            _field("limit", limit, "decimal", str(s["limit_n"]), help="From 1 to 100."),
        ],
        seen=s["version"],
    )


def _add_form() -> dict:
    kinds = [{"value": "rss", "label": "Feed"}, {"value": "reddit", "label": "Reddit"}]
    return _form(
        "Add a source",
        [
            _field("kind", "Kind", "choice", "rss", choices=kinds),
            _field("url", "Address (or r/name)", help="It is read once before it is saved."),
            {**_field("title", "Title"), "required": False},
            _section("other"),
            _field("limit", "Limit", "decimal", "5", help="From 1 to 100."),
        ],
        "Add",
    )


def _source(s: dict) -> dict:
    times = f" ({s['fail_count']} times in a row)" if s["fail_count"] > 1 else ""
    return {
        "id": s["id"],
        "title": s["title"],
        "address": s["shown"],
        "facts": f"{s['section_label']} · {s['today']} in 24 hours, {s['week']} in 7 days",
        "score": view.score(s["score"]),
        "enabled": bool(s["enabled"]),
        "read_at": api.iso(s["last_ok"]),
        "problem": f"{s['last_error']}{times}" if s["last_error"] else None,
        # it stays after a fetch that stored everything, so its day goes with it
        "note": f"{pages.day(s['capped'][:10])}: {s['capped'][20:]}" if s["capped"] else None,
        "form": _source_form(s),
    }


def _text_form(db: DB, name: str) -> dict:
    label, note = view.TEXTS[name]
    now = store.text(db, name)
    field = {**_field("value", label, "long", now["text"], help=note), "required": False}
    return _form(label, [field], seen=now["version"])


def _typed(body: dict, name: str) -> str:
    """A field of a sent form: the phone leaves out one that is empty."""
    value = body.get(name, "")
    try:
        value.encode()  # half of a surrogate pair is no text, and cannot be stored
    except (AttributeError, UnicodeEncodeError):
        raise api.Problem(422, f'Send "{name}" as text.', field=name) from None
    return value.strip()


def _seen(body: dict) -> int:
    text = _typed(body, "seen")
    if not (text.isascii() and text.isdigit() and len(text) < 10):
        raise api.Problem(422, 'Send "seen" as the form has it.')
    return int(text)


def _limit(body: dict) -> int:
    text = _typed(body, "limit")
    return int(text) if text.isascii() and text.isdigit() and len(text) < 4 else 0


def mount(app: Any, db: DB, check: Callable[[dict], Any], reddit_ok: Callable[[], bool]) -> None:
    """``check`` reads a new source once and raises ValueError with what went wrong."""

    @app.get(f"{api.PREFIX}/sources")
    def _sources(request: Request) -> dict:
        """Every source the filters leave, by title. ``section``, ``enabled`` (on or off) and
        ``failing`` are the page's own."""
        return {
            "items": [_source(s) for s in view.sources(db, request.query_params)],
            "notice": None if reddit_ok() else "Reddit sources are not read: it is not set up.",
            "sections": [{"value": slug, "label": label} for slug, label in SECTIONS],
            "form": _add_form(),
        }

    @app.post(f"{api.PREFIX}/sources", status_code=201)
    def _add(body: dict = Body(...)) -> dict:
        try:
            kind, title, url, section = (
                _typed(body, n) for n in ("kind", "title", "url", "section")
            )
            fields = sources.clean(kind, title, url, section, _limit(body))
            sources.add(db, fields, check)
        except ValueError as e:
            raise api.Problem(422, str(e)) from None
        return {"message": "Source added."}

    @app.put(f"{api.PREFIX}/sources/{{source_id}}")
    def _change(source_id: Annotated[int, Path(lt=2**63)], body: dict = Body(...)) -> dict:
        section, limit = _typed(body, "section"), _limit(body)
        if section not in dict(SECTIONS):
            raise api.Problem(422, "Section is not one of the choices.", field="section")
        if not 1 <= limit <= 100:
            raise api.Problem(422, "Limit must be a whole number from 1 to 100.", field="limit")
        wanted = {"enabled": int(bool(_typed(body, "enabled"))), "section": section}
        said = sources.change(db, source_id, _seen(body), {**wanted, "limit_n": limit})
        row = db.one("SELECT * FROM sources WHERE id = ?", source_id)
        if said == "missing" or row is None:
            raise api.Problem(404, "This source is no longer here.")
        if said == "stale":
            raise api.Problem(409, STALE, form=_source_form(row))
        return {"message": "Saved." if said == "saved" else "Nothing changed."}

    @app.get(f"{api.PREFIX}/profile")
    def _profile() -> dict:
        found = view.learned(db)
        lists = [
            ("Sources liked most", [(s["title"], s["score"]) for s in found["top"]]),
            ("Sources liked least", [(s["title"], s["score"]) for s in found["bottom"]]),
            ("Sections", found["topics"]),
        ]
        return {
            "texts": [
                {"name": n, "label": label, "help": note, "form": _text_form(db, n)}
                for n, (label, note) in view.TEXTS.items()
            ],
            "learned": [
                {"title": t, "rows": [{"label": k, "value": view.score(v)} for k, v in rows]}
                for t, rows in lists
                if rows
            ],
            "votes": [
                {
                    "id": v["id"],
                    "title": v["title"],
                    "facts": f"{v['vote'].capitalize()} · {v['source_title']}",
                    "at": api.iso(v["voted_at"]),
                }
                for v in found["votes"]
            ],
        }

    @app.put(f"{api.PREFIX}/profile/{{name}}")
    def _save(name: str, body: dict = Body(...)) -> dict:
        if name not in view.TEXTS:
            raise api.Problem(404, "No such text.")
        value, seen = _typed(body, "value").replace("\r\n", "\n"), _seen(body)
        if store.text(db, name)["text"] == value:
            return {"message": "Nothing changed."}
        if not store.save_text(db, name, value, seen):
            form = _text_form(db, name)
            # the phone keeps what was typed in the field, so the newer text is shown in its help
            (field,) = form["groups"][0]["fields"]
            field["help"] = f"Saved now:\n{field['value'] or 'Nothing'}"
            raise api.Problem(409, STALE_TEXT, form=form)
        return {"message": "Saved."}
