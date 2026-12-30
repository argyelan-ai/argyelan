"""Thin wrapper: omp correction through the shared transcript backfill.

Old CLI kept: ``--dry-run`` computes but does not write; without it the
correction is applied and now needs ``--backup <file>`` like the new script.
The shared service books missing omp answers too and repairs cache-read
splits; Claude and other programs are skipped here.
"""
from __future__ import annotations

import argparse
import asyncio
import logging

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("backfill_omp")


async def _run(args: argparse.Namespace) -> None:
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        run = await run_backfill(
            session,
            apply=not args.dry_run,
            backup=args.backup,
            since=args.since,
            tz=args.tz,
            agent_base_paths=args.agent_base_path,
            places_root=args.places_root,
            heads_root=args.heads_root,
            require_backup=True,
            programs={"omp"},
        )
    if args.dry_run:
        print(format_report(run, args.tz))
        corrected = run.stats.get("planned_updates", 0)
        matched = run.stats.get("matched_rows", 0)
    else:
        corrected = run.applied["updated"]
        matched = run.stats.get("matched_rows", 0)
    logger.info(
        "omp token backfill%s: files_scanned=%d events_matched=%d events_corrected=%d",
        " (dry-run)" if args.dry_run else "",
        run.stats.get("files", 0), matched, corrected,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="Compute corrections but do not commit.")
    parser.add_argument("--backup", metavar="FILE",
                        help="A pg_dump younger than one hour; needed without --dry-run.")
    parser.add_argument("--since", type=_parse_since, default=DEFAULT_SINCE)
    parser.add_argument("--tz", default="UTC")
    parser.add_argument("--agent-base-path", action="append", default=None)
    parser.add_argument("--heads-root", default=None)
    parser.add_argument("--places-root", default=None)
    args = parser.parse_args()
    if not args.dry_run and not args.backup:
        parser.error("apply needs --backup <file> (a pg_dump check younger than one hour)")
    try:
        asyncio.run(_run(args))
    except (BackupError, BackfillBusy) as exc:
        logger.error("%s", exc)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
