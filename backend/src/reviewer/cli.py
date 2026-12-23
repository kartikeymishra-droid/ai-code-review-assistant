"""Operator commands: inspect and retry runs.

python -m reviewer.cli runs [--status failed] [--limit 20]
python -m reviewer.cli show RUN_ID
python -m reviewer.cli retry RUN_ID
"""

import argparse
import getpass
import sys
import uuid

from sqlalchemy import select

from reviewer.db import transaction
from reviewer.jobs.runs import retry_failed
from reviewer.models import ReviewRun, RunStatus


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reviewer")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("runs")
    listing.add_argument("--status", choices=[s.value for s in RunStatus])
    listing.add_argument("--limit", type=int, default=20)
    for name in ("show", "retry"):
        commands.add_parser(name).add_argument("run_id", type=uuid.UUID)
    args = parser.parse_args(argv)

    with transaction() as session:
        if args.command == "runs":
            query = select(ReviewRun).order_by(ReviewRun.created_at.desc()).limit(args.limit)
            if args.status:
                query = query.where(ReviewRun.status == args.status)
            for item in session.scalars(query):
                name = f"{item.repository.full_name}#{item.pr_number}"
                print(
                    f"{item.id}  {item.status.value:<10} {name} "
                    f"{item.head_sha[:7]}  try {item.attempt}  {item.error_code or ''}"
                )
            return 0
        run = session.get(ReviewRun, args.run_id)
        if run is None:
            print("No such run", file=sys.stderr)
            return 1
        if args.command == "show":
            for name in (
                "id", "status", "status_reason", "error_code", "attempt", "next_attempt_at",
                "lease_expires_at", "base_sha", "head_sha", "analysis_version", "provider",
                "model", "prompt_version", "correlation_id", "created_at", "finished_at",
            ):  # fmt: skip
                print(f"{name:<18} {getattr(run, name)}")
            print(f"{'findings':<18} {len(run.findings)}")
            print(f"{'publication':<18} {run.publication.status if run.publication else None}")
            return 0
        if not retry_failed(session, run, f"cli:{getpass.getuser()}", None):
            print(f"Run is {run.status.value}; only failed runs can be retried", file=sys.stderr)
            return 1
        print("Queued")
        return 0


if __name__ == "__main__":
    sys.exit(main())
