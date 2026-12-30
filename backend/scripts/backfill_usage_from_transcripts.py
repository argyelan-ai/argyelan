"""Backfill missing answers and prices from Claude Code and omp transcripts.

Dry run by default: prints one table per week/program and one by model, split
inside/outside Argyelan, and writes nothing. ``--apply`` requires a
``--backup`` pg_dump file younger than one hour that this script checks.
One calculation path: the harvester's own parsing, keys, booking, attribution
and price functions (app/services/usage_backfill.py).

Usage inside the backend container:
    docker compose -p mission-control exec -u mcuser backend python -m scripts.backfill_usage_from_transcripts --tz Europe/Berlin
    docker compose -p mission-control exec -u mcuser backend python -m scripts.backfill_usage_from_transcripts --tz Europe/Berlin --apply --backup /path/to/backup.sql.gz
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from app.database import engine
from app.services.usage_backfill import (
    DEFAULT_SINCE,
    BackfillBusy,
    BackupError,
    _parse_since,
    format_report,
    run_backfill,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession


def _run(args: argparse.Namespace):
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async def go():
        async with maker() as session:
            run = await run_backfill(
                session,
                apply=args.apply,
                backup=args.backup,
                since=args.since,
                tz=args.tz,
                agent_base_paths=args.agent_base_path,
                boss_base_paths=args.boss_base_path,
                heads_root=args.heads_root,
                places_root=args.places_root,
                batch=args.batch,
            )
            print(format_report(run, args.tz))
            if args.apply:
                print(f"applied: updated={run.applied['updated']} inserted={run.applied['inserted']} "
                      f"skipped={run.applied.get('skipped', 0)}")
            else:
                print(f"dry run: planned updates={run.stats.get('planned_updates', 0)} "
                      f"missing={run.stats.get('missing_rows', 0)}")
            return run
    return asyncio.run(go())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Write the changes (default: dry run).")
    parser.add_argument("--backup", metavar="FILE",
                        help="A pg_dump gzip younger than one hour; checked before --apply writes.")
    parser.add_argument("--since", type=_parse_since, default=DEFAULT_SINCE,
                        help="Oldest timestamp to read (default: 2026-10-12T00:00:00+00:00).")
    parser.add_argument("--tz", default="UTC", help="Time zone of week boundaries (default: UTC).")
    parser.add_argument("--batch", type=int, default=1_000,
                        help="Rows/answers per transaction (default: 1000).")
    parser.add_argument("--agent-base-path", action="append", default=None,
                        help="Override an agent transcript base folder (repeatable).")
    parser.add_argument("--boss-base-path", action="append", default=None,
                        help="Override a host Claude transcript base folder (repeatable).")
    parser.add_argument("--heads-root", default=None, help="Override the head-runs root.")
    parser.add_argument("--places-root", default=None, help="Override the places root.")
    args = parser.parse_args()
    if args.apply and not args.backup:
        parser.error("--apply needs --backup <file> (a pg_dump check younger than one hour)")
    if args.batch <= 0:
        parser.error("--batch must be positive")
    try:
        _run(args)
    except (BackupError, BackfillBusy) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
