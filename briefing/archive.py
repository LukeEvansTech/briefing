"""A second copy of a saved article, at raindrop.io: only its address and title are sent.

Saving an article queues it here in the save's own transaction (``queue``); a scheduled pass
sends what waits (``run``), so a save neither waits for the archive nor fails with it. Taking an
article off the saved list leaves the archive's copy alone. Off without a token.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from fieldkit import net, runs
from fieldkit.db import DB

log = logging.getLogger(__name__)
API = "https://api.raindrop.io/rest/v1"
TAG = "briefing"
BATCH = 20  # saves a pass: two calls each, and the service takes 120 calls a minute
REFUSED = (400, 413, 422)  # about this address; any other failure is the service's


class Refused(Exception):
    """The archive will not take this address, now or later."""


class Down(Exception):
    """The archive did not do its work. The text is this app's own words."""


def queue(c: sqlite3.Connection, key: str, saved: bool) -> None:
    """In the transaction that saves an article, or takes it off the list."""
    if not saved:  # not sent yet, so there is nothing to keep
        c.execute("DELETE FROM archive_sends WHERE item_id = ? AND sent IS NULL", (key,))
        return
    c.execute(
        "INSERT INTO archive_sends (item_id, queued) VALUES (?, ?) ON CONFLICT (item_id) DO NOTHING",
        (key, runs.now()),
    )


def oldest(db: DB) -> float:
    """When the oldest save still to be sent was made, as a Unix time; 0 for none. One the
    archive refused is not waiting."""
    row = db.one("SELECT MIN(queued) AS at FROM archive_sends WHERE sent IS NULL AND refused = 0")
    return runs.parse(row["at"]).timestamp() if row and row["at"] else 0.0


def _ask(token: str, path: str, body: dict) -> Any:
    said = net.request(
        "POST",
        API + path,
        json_body=body,
        bearer=token,
        timeout=20,
        retry=net.Retry(attempts=1, deadline=30),
        raise_for_status=False,
    )
    if said.status in REFUSED:
        raise Refused(f"HTTP {said.status}")
    if said.status != 200:
        raise Down(f"HTTP {said.status}")
    try:
        return said.json()
    except ValueError:
        raise Down("an answer that is not JSON") from None


def _send(token: str, url: str, title: str) -> str:
    """The archive's id for the address, sent only when it does not hold it already: an earlier
    try may have arrived though its answer did not."""
    there = _ask(token, "/import/url/exists", {"urls": [url]})
    if there.get("result") and there.get("ids"):
        return str(there["ids"][0])
    made = _ask(token, "/raindrop", {"link": url, "title": title, "tags": [TAG], "pleaseParse": {}})
    return str(made["item"]["_id"])


def run(db: DB, token: str) -> None:
    """Send what waits, the least tried first. The first failure that is the service's ends the
    pass: the rest wait for the next one. A story waits for its copy too, which says what article
    a Reddit post links to."""
    waiting = db.all(
        "SELECT item_id FROM archive_sends WHERE sent IS NULL AND refused = 0"
        " AND item_id IN (SELECT item_id FROM article_copies) ORDER BY tries, queued LIMIT ?",
        BATCH,
    )
    for (item,) in waiting if token else []:
        row = db.one(  # now, since it may have been unsaved while the others were sent
            "SELECT coalesce(nullif(a.url, ''), i.url) AS url, i.title FROM archive_sends q"
            " JOIN items i ON i.id = q.item_id JOIN article_copies a ON a.item_id = q.item_id"
            " WHERE q.item_id = ?",
            item,
        )
        if row is None:
            continue
        try:
            found = _send(token, row["url"], row["title"])
        except Refused as e:
            log.warning("the archive refused story %s: %s", item, e)
            db.run("UPDATE archive_sends SET refused = 1 WHERE item_id = ?", item)
        except Exception as e:  # pylint: disable=broad-exception-caught
            why = str(e) if isinstance(e, Down) else type(e).__name__
            log.warning("story %s not sent to the archive: %s", item, why)
            db.run("UPDATE archive_sends SET tries = tries + 1 WHERE item_id = ?", item)
            return
        else:
            db.run(
                "UPDATE archive_sends SET sent = ?, archive_id = ? WHERE item_id = ?",
                runs.now(),
                found,
                item,
            )
