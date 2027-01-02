"""The two models: one that sorts (cheap, many calls) and one that ranks and writes.

Every prompt names its task on its first line and carries what it is about between ``<data>``
and ``</data>`` as JSON: someone else's text, which the prompt tells the model to treat as data.
Answers are parsed as one JSON object; the callers take from them only what they validate.

``BRIEFING_FAKE_LLM=1`` (development builds only) swaps both for ``Fake``, which answers from
the data alone, so no model is called. Everything else is unchanged: feeds, Reddit, articles
and mail still use the network (``scripts/demo.py`` is the run that reaches none).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from fieldkit import llm_cache
from fieldkit.db import DB
from fieldkit.llm import LLM, Completion, parse_json

from .config import SLUGS, Settings
from .feeds import squash

log = logging.getLogger(__name__)
TIMEOUT = 300  # seconds a model call may take: a big batch under load took longer than 180

URLISH = re.compile(r"https?://|www\.|[<>]", re.I)
DATA = re.compile(r"<data>\n(.*)\n</data>", re.S)


def data_block(value: Any) -> str:
    """The prompt's data, as JSON. ``<`` is escaped so the text cannot close the block."""
    return "<data>\n" + json.dumps(value, ensure_ascii=False).replace("<", "\\u003c") + "\n</data>"


def sentence(value: Any, cap: int) -> str:
    """A model's sentence, kept only as short plain text: no links, no markup."""
    if not isinstance(value, str):
        return ""
    # half of a character pair is no text: it could be neither stored nor sent
    text = squash(value.encode("utf-8", "replace").decode())
    return "" if URLISH.search(text) else text[:cap]


class _Watched:
    """The model, noting how its last answer ended."""

    def __init__(self, model: Any) -> None:
        self._model = model
        self.model = model.model
        self.finish: str | None = None
        self.called = self.failed = False

    def complete_full(self, *args: Any, **kw: Any) -> Any:
        out = self._model.complete_full(*args, **kw)
        self.called, self.failed = True, out is None
        self.finish = getattr(out, "finish", None)
        return out


def _why(called: bool, failed: bool, finish: str | None) -> str:
    """Why a model call gave nothing usable, in words that hold no prompt or answer text."""
    if failed:
        return "the call failed (timeout or connection)"
    if called and finish not in llm_cache.NORMAL_STOPS:
        return f"the answer ended with finish reason {finish!r}"
    return "the answer was unparsable or incomplete"


def ask(
    db: DB,
    model: Any,
    prompt: str,
    max_tokens: int,
    extra: dict | None = None,
    ok: Callable[[dict], bool] | None = None,
    store: bool = True,
) -> Any:
    """One JSON answer through the answer cache, or None. A failed call, an empty or cut-off
    answer, one with no JSON object and one ``ok`` refuses are None and never stored, so they
    are asked again. With ``store`` False (a dry run) the model is asked directly and nothing
    is written."""
    first = prompt.split("\n", 1)[0]
    task = first[:40] if first.startswith("TASK:") else "model call"  # the template, never data
    if not store:
        done = model.complete_full(prompt, None, max_tokens, extra=extra)
        found = parse_json(done.text) if done and done.finish in llm_cache.NORMAL_STOPS else None
        if found and (ok is None or ok(found)):
            return found
        log.warning(
            "%s on %s: %s",
            task,
            model.model,
            _why(True, done is None, getattr(done, "finish", None)),
        )
        return None
    # shortcut: llm_cache.ask returns a cut-off answer without saying so (it only declines to
    # store it), so the finish reason is read here; drop this when fieldkit reports it.
    watched = _Watched(model)
    answer = llm_cache.ask(db, watched, prompt, max_tokens=max_tokens, ok=ok, extra=extra)
    if answer is None or (watched.called and watched.finish not in llm_cache.NORMAL_STOPS):
        log.warning(
            "%s on %s: %s", task, model.model, _why(watched.called, watched.failed, watched.finish)
        )
        return None
    return answer


def sorter(s: Settings) -> Any:
    if s.fake_llm:
        return Fake(s.model_sort)
    return LLM(s.common.llm_url, s.common.llm_key, s.model_sort, timeout=TIMEOUT)


def writer(s: Settings) -> Any:
    if s.fake_llm:
        return Fake(s.model_write)
    return LLM(s.common.llm_url, s.common.llm_key, s.model_write, timeout=TIMEOUT)


class Fake:
    """A stand-in model for development: deterministic answers built from the prompt's data."""

    WORDS = {
        "security": ("vulnerab", "exploit", "patch", "cve", "breach"),
        "microsoft": ("microsoft", "intune", "azure", "entra", "365"),
        "ai": ("model", "agent", " ai ", "llm"),
        "selfhosted": ("kubernetes", "self-host", "homelab", "container"),
        "hardware": ("router", "switch", "apple", "chip", "nas"),
        "home": ("home assistant", "printer", "3d"),
        "screen": ("film", "series", "anime", "trailer"),
        "collecting": ("collect", "figure", "card"),
        "retro": ("retro", "console", "arcade"),
    }

    def __init__(self, model: str) -> None:
        self.model = model
        self.url = "fake"

        class _Usage:
            calls, cost = 0, 0.0

        self.usage = _Usage()

    def complete_full(self, prompt: str, *_args: Any, **_kw: Any) -> Completion:
        self.usage.calls += 1
        found = DATA.search(prompt)
        data = json.loads(found.group(1)) if found else {}
        task = prompt.split("\n", 1)[0]
        if task.startswith("TASK: sort"):
            out: dict = {"items": [self._sort(i, data) for i in data.get("items", [])]}
        elif task.startswith("TASK: rank"):
            ranked = sorted(data.get("candidates", []), key=lambda c: -len(c["title"]))
            out = {
                "ranked": [
                    {
                        "id": c["id"],
                        "score": max(5, 95 - 4 * n),
                        "why": f"It bears on {c['section']}.",
                    }
                    for n, c in enumerate(ranked)
                ]
            }
        elif task.startswith("TASK: find"):
            out = {"same": []}
        else:
            title = data.get("title", "the story")
            out = {
                "summary": f"This is an invented summary of {title}. It says what happened.",
                "points": [f"An invented point about {title}.", "A second invented point."],
                "matters": "It matters for an invented reason.",
                "know": "There is an invented date to remember.",
            }
        return Completion(json.dumps(out), "stop")

    def _sort(self, item: dict, data: dict) -> dict:
        words = f" {item['title']} {item['text']} ".lower()
        section = next((s for s, ws in self.WORDS.items() if any(w in words for w in ws)), "other")
        kit = next((k for k in data.get("kit", []) if k.lower() in words), None)
        customer = next((k for k in data.get("customer", []) if k.lower() in words), None)
        story = " ".join(re.findall(r"[a-z0-9]+", item["title"].lower())[:4]) or None
        return {
            "id": item["id"],
            "section": section if section in SLUGS else "other",
            "story": story,
            "kit": kit,
            "customer": customer,
            "urgent": bool(kit and "exploit" in words),
            "exploited": bool(kit and "exploited" in words),
        }
