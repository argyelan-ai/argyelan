"""One-off: remove usage rows that count one answer several times (ADR-123).

Dry run by default: prints a table per week and per source, writes nothing.
``--apply`` copies the surplus rows to ``model_usage_events_removed``, deletes
them and recomputes every cost with the current price table. It can be
stopped and started again at any time; a second run changes nothing. How the
rows are matched: app/services/usage_count_once.py.

Before --apply:
1. Stop the token harvester. It runs in the mc-worker, not in the backend:
   docker compose -p mission-control stop mc-worker
   (If it runs, the script stops with CleanupMismatch: nothing is lost, start
   it again. Afterwards: docker compose -p mission-control start mc-worker)
2. Take a database backup. Only the backup has the old amounts: the way back
   of migration 0250 restores the removed rows, not the costs from before.
3. Look at the dry run. The container below applies pending migrations before
   it runs the script, also for the dry run.

Usage (a one-off backend container; the backend itself can keep running):
    docker compose -p mission-control run --rm --no-deps backend python -m scripts.count_answers_once
    docker compose -p mission-control run --rm --no-deps backend python -m scripts.count_answers_once --apply --backup-done
"""
import argparse
import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.services.token_harvester import recompute_event_costs
from app.services.usage_baseline import zone
from app.services.usage_count_once import (
    Plan,
    Week,
    apply_plan,
    load_prices,
    load_rows,
    make_plan,
    per_harness,
    read_answer_keys,
    transcript_paths,
    weekly,
)


def format_weeks(weeks: list[Week]) -> str:
    lines = [
        "| Week from | Rows | Answers | USD booked | USD counted once | USD once, current prices "
        "| Without price | Transcript exists |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    total = Week(start=None)  # type: ignore[arg-type]
    for week in weeks:
        for name in ("rows", "answers", "usd_booked", "usd_once", "usd_priced", "unpriced",
                     "in_scope", "with_transcript"):
            setattr(total, name, getattr(total, name) + getattr(week, name))
    for label, week in [*((w.start.isoformat(), w) for w in weeks), ("Total", total)]:
        covered = f"{100 * week.with_transcript / week.in_scope:.0f} %" if week.in_scope else "-"
        lines.append(
            f"| {label} | {week.rows} | {week.answers} | {week.usd_booked:.2f} | {week.usd_once:.2f} "
            f"| {week.usd_priced:.2f} | {week.unpriced} | {covered} |"
        )
    return "\n".join(lines)


def format_harnesses(plan: Plan) -> str:
    lines = ["| Source | Rows | Surplus (transcript) | Surplus (600 s rule) | Keys to fill in |",
             "|---|---:|---:|---:|---:|"]
    for name, n in per_harness(plan).items():
        lines.append(f"| {name} | {n['rows']} | {n['transcript']} | {n['window']} | {n['keys']} |")
    return "\n".join(lines)


async def _run(apply: bool, tz: str) -> None:
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        keys = read_answer_keys(await transcript_paths(session))
        plan = make_plan(await load_rows(session), keys)
        print(format_weeks(weekly(plan, await load_prices(session), zone(tz))))
        print()
        print(format_harnesses(plan))
        print()
        await session.rollback()  # end the read transaction
        if not apply:
            costs = await recompute_event_costs(session, apply=False)
            print(f"dry run: {len(plan.surplus_ids)} surplus rows, "
                  f"{sum(a.needs_key for a in plan.answers)} keys to fill in, "
                  f"{costs} costs that differ from the price table (surplus rows included)")
            return
        filled = sum(a.needs_key for a in plan.answers)
        removed = await apply_plan(session, plan)
        costs = await recompute_event_costs(session)
        print(f"applied: {removed} rows removed, {filled} keys filled in, {costs} costs changed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Write the change (default: dry run).")
    parser.add_argument("--backup-done", action="store_true",
                        help="Confirms that a database backup was taken; --apply needs it.")
    parser.add_argument("--tz", default="UTC", help="Time zone the weeks are counted in (default: UTC).")
    args = parser.parse_args()
    if args.apply and not args.backup_done:
        parser.error("--apply deletes rows: take a database backup first, then add --backup-done")
    asyncio.run(_run(args.apply, args.tz))


if __name__ == "__main__":
    main()
