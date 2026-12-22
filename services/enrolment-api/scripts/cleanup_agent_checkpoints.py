"""Cleanup script for expired LangGraph Postgres checkpoint threads.

Defaults to dry-run (counts only). Pass ``--delete`` to actually remove expired
threads via ``AsyncPostgresSaver.adelete_thread``. Never prints DSNs or PII.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent.memory import cleanup_old_checkpoints  # noqa: E402
from app.config import get_settings  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Inspect or prune expired LangGraph Postgres checkpoint threads."
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=settings.AGENT_CHECKPOINT_RETENTION_DAYS,
        help="Prune threads whose latest checkpoint is older than N days.",
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        default=False,
        help="Actually delete expired threads (default is dry-run: counts only).",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> dict:
    return await cleanup_old_checkpoints(
        retention_days=args.retention_days,
        delete=bool(args.delete),
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    summary = asyncio.run(_run(args))
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
