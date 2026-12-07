"""Run one daily raw-retention and aggregate cleanup pass."""

import argparse
import asyncio
import json
import logging
import os
import time
from typing import Sequence

from sqlalchemy.engine import make_url

from maximus.backend.retention import retain_daily, retention_preview


def validate_database_target(expected: str, database_url: str | None = None) -> str:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    try:
        actual = make_url(url).database
    except Exception as error:
        raise RuntimeError("DATABASE_URL is invalid") from error
    if not expected or actual != expected:
        raise RuntimeError("configured database does not match --expected-database")
    return actual


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-database", required=True,
                        help="database name that must match DATABASE_URL")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="execute", action="store_false",
                      help="show eligible rows without changing the database (default)")
    mode.add_argument("--execute", action="store_true", help="perform retention deletions")
    parser.set_defaults(execute=False)
    return parser.parse_args(argv)


async def run(argv: Sequence[str] | None = None) -> dict:
    args = parse_args(argv)
    started = time.monotonic()
    database = None
    stats: dict[str, int] = {}
    try:
        database = validate_database_target(args.expected_database)
        if not args.execute:
            preview = await retention_preview()
            result = {"event": "maximus_retention", "result": "dry_run", "database": database,
                      **preview, "duration_seconds": round(time.monotonic() - started, 3)}
            print(json.dumps(result, sort_keys=True))
            return result
        await retain_daily(stats=stats)
        result = {"event": "maximus_retention", "result": "success", "database": database,
                  **stats, "duration_seconds": round(time.monotonic() - started, 3)}
        print(json.dumps(result, sort_keys=True))
        return result
    except Exception as error:
        logging.error(json.dumps({"event": "maximus_retention", "result": "failure",
                                  "database": database, **stats,
                                  "duration_seconds": round(time.monotonic() - started, 3),
                                  "error_type": type(error).__name__}, sort_keys=True))
        raise


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(run(argv))


if __name__ == "__main__":
    main()
