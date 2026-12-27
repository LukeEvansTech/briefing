"""Command line: ``python -m briefing serve | fetch | sort | edition | mail | seed |
push-test | push-forget DEVICE``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from fieldkit import logs, push

from . import config, edition, fetch, letter, sources
from .db import EDITION, EDITION_LOCK, open_db


def main(argv: list[str] | None = None) -> int:  # pylint: disable=too-many-return-statements
    ap = argparse.ArgumentParser(prog="briefing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="the web app, with the schedules")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    f = sub.add_parser("fetch", help="read the sources once, then sort")
    f.add_argument("--source", type=int, help="only this source id (even when off)")
    f.add_argument("--dry-run", action="store_true", help="read, store nothing")
    sub.add_parser("sort", help="sort items still waiting")
    e = sub.add_parser("edition", help="build (and mail) an edition")
    e.add_argument("--day", type=edition.valid_day, help="YYYY-MM-DD; default today")
    e.add_argument("--rebuild", action="store_true", help="build a day that is already built")
    e.add_argument("--no-mail", action="store_true")
    e.add_argument("--dry-run", action="store_true", help="rank and list the picks, write nothing")
    m = sub.add_parser("mail", help="send a day's mail again")
    m.add_argument("--day", type=edition.valid_day, required=True)
    sub.add_parser("push-forget", help="remove one phone by prefix").add_argument("device")
    sub.add_parser("push-test", help="one test alert to every phone signed up for alerts")
    sd = sub.add_parser("seed", help="import sources and texts from a JSON file")
    sd.add_argument("file", type=Path)
    sd.add_argument("--replace", action="store_true", help="overwrite profile, kit and customer")
    sd.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    logs.setup()
    s = config.load()

    if args.cmd == "serve":
        import uvicorn  # pylint: disable=import-outside-toplevel

        from .web import create_app  # pylint: disable=import-outside-toplevel

        app = create_app(s, start_scheduler=True)
        uvicorn.run(app, host=args.host, port=args.port, log_config=None)
        return 0
    db = open_db(s.common.db_path)
    if args.cmd == "fetch":
        if args.dry_run:
            print("\n".join(fetch.dry_run(db, s, args.source)))
            return 0
        run_id = fetch.run(db, s, "manual", args.source)
        if not run_id:
            print("another fetch is running")
            return 1
        row = db.one("SELECT status FROM fetch_runs WHERE id = ?", run_id)
        print(f"fetch run {run_id}: {row['status']}")
        return 1 if row["status"] == "failed" else 0  # partial is a normal day: a dead feed
    if args.cmd == "push-forget":
        said = push.forget_device(db, args.device)
        print(said)
        return 0 if said == "removed" else 1
    if args.cmd == "push-test":
        print(push.report(push.test(db, s.common)))
        return 0
    if args.cmd == "sort":
        if not s.llm_on:
            print("no model configured (BRIEFING_LLM_URL)")
            return 1
        run_id = fetch.sort_only(db, s)
        if not run_id:
            print("a fetch is running")
            return 1
        row = db.one("SELECT status FROM fetch_runs WHERE id = ?", run_id)
        print(f"sort run {run_id}: {row['status']}")
        return 0 if row["status"] == "success" else 1
    if args.cmd == "edition":
        if args.dry_run:
            print("\n".join(edition.dry_run(db, s, args.day, rebuild=args.rebuild)))
            return 0
        run_id, said = edition.run(db, s, "manual", args.day, args.rebuild, not args.no_mail)
        print(
            "already built (use --rebuild)"
            if said == edition.ALREADY
            else f"edition run {run_id}: {said}"
        )
        return 0 if run_id and not said.startswith("failed") else 1
    if args.cmd == "mail":
        if not db.one("SELECT 1 FROM days WHERE day = ?", args.day):
            print("no edition for that day")
            return 1
        with EDITION.only(db, EDITION_LOCK) as mine:
            if not mine:
                print("busy")
                return 1
            said = letter.deliver(db, s, args.day)
        print(said)
        return 0 if said in ("sent", letter.NOTHING) else 1
    if args.cmd == "seed":
        print("\n".join(sources.seed(db, args.file, args.replace, args.dry_run)))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
