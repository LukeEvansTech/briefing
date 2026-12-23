"""The pages on localhost with invented sources and items, both models faked, for a look in a
browser. Nothing here reaches a network: feeds are parsed from the tests' invented samples,
every article is one invented page (some refuse to be read, as a paywall does) and the mail is written to a file instead of sent.

    python scripts/demo.py [port] [mail-file]
"""

import os
import sys
import tempfile
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for name in [n for n in os.environ if n.startswith(("BRIEFING_", "REDDIT_"))]:
    del os.environ[name]
os.environ["BRIEFING_DATA"] = tempfile.mkdtemp(prefix="briefing-demo-")
os.environ["BRIEFING_FAKE_LLM"] = "1"
os.environ["BRIEFING_ALLOWED_HOSTS"] = "localhost,127.0.0.1"
os.environ["BRIEFING_PUBLIC_URL"] = "http://localhost"

# pylint: disable=wrong-import-position
import uvicorn  # noqa: E402
from briefing import config, edition, feeds, fetch, letter, votes  # noqa: E402
from briefing.db import open_db, save_text  # noqa: E402
from briefing.feeds import Entry  # noqa: E402
from briefing.web import create_app  # noqa: E402
from fieldkit import net  # noqa: E402
from tests import data  # noqa: E402

STORIES = [
    (
        "Example Security Weekly",
        "security",
        [
            ("Widgetd 4 flaw is being exploited, patch now", "Attackers exploit a widgetd 4 bug."),
            ("New phishing kit targets invented banks", "A kit seen in the wild."),
        ],
    ),
    (
        "Vendor Blog",
        "microsoft",
        [
            ("Cloud Suite sign-in retires basic login in March", "Cloud Suite sign-in changes."),
            ("Example Device Manager adds a new compliance rule", "A new rule for devices."),
        ],
    ),
    (
        "Agents Digest",
        "ai",
        [
            ("A coding agent learns to run its own tests", "The model runs tests."),
            ("New open model tops an invented leaderboard", "A model release."),
        ],
    ),
    (
        "Homelab Herald",
        "selfhosted",
        [
            ("Kubernetes 2.0 drops an old API", "A kubernetes change."),
            ("A self-hosted photo library reaches 1.0", "Self-host your photos."),
        ],
    ),
    ("Retro Corner", "retro", [("Retro console gets a new cartridge", "A retro release.")]),
]

s = config.load()
db = open_db(s.common.db_path)
save_text(db, "profile", "An invented reader who runs a small network and likes retro games.", 1)
save_text(db, "kit", "Widgetd 4\nExample Router 7", 1)
save_text(db, "customer", "Cloud Suite sign-in\nExample Device Manager", 1)
for n, (title, section, stories) in enumerate(STORIES):
    sid = data.source(db, title, f"https://source{n}.example/feed", section)
    made = [
        Entry(f"g{n}-{k}", f"https://source{n}.example/{k}", t, x)
        for k, (t, x) in enumerate(stories)
    ]
    fetch.store(db, sid, made + data.entries(3, prefix=f"Minor{n}"))
sid = data.source(db, "Atom Example", "https://atom.example/feed.xml", "other")
fetch.store(db, sid, feeds.parse(data.ATOM, "https://atom.example/feed.xml"))
db.run("UPDATE sources SET last_ok = datetime('now') WHERE id != ?", sid)
fetch.run(db, s, "manual", reader=type("R", (), {"read": lambda self, src: (None, None, None)})())


def _web(url, *_a, **_k):
    """One invented article and its picture; every third story's page refuses to be read."""
    if "/img/" in url:
        return data.page(data.picture(), "image/png", url)
    if url.endswith("1"):
        raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)
    return data.page(data.ARTICLE, url=url)


net.open_public = _web
edition.run(db, s, "manual", mail=False)
db.run("UPDATE sources SET last_error = 'HTTP 503', fail_count = 3 WHERE id = ?", sid)
day = db.one("SELECT day FROM days")["day"]
first = db.one("SELECT id, version FROM items WHERE lead = 1")
votes.vote(db, first["id"], "good", first["version"])
db.run("UPDATE days SET mail_state = 'sent', mailed_at = datetime('now')")
if len(sys.argv) > 2:
    Path(sys.argv[2]).write_text(
        letter.render(s, letter.content(db, day), db=db)[1], encoding="utf-8"
    )

# The served pages reach no network either: "Fetch now" and "Add source" read nothing new.
fetch.Reader.read = lambda self, src: ([], None, None)  # type: ignore[method-assign]
port = int(sys.argv[1]) if len(sys.argv) > 1 else 8798
uvicorn.run(create_app(s, db), host="127.0.0.1", port=port)
