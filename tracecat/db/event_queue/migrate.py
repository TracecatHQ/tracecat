"""CLI and programmatic entrypoint for event queue Postgres migrations."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from pathlib import Path

from alembic import command as alembic_command
from tracecat import config
from tracecat.db.event_queue.engine import (
    EVENT_QUEUE_DB_URI_ATTRIBUTE,
    build_alembic_config,
    normalize_event_queue_db_uri,
)
from tracecat.db.migration_lock import migration_advisory_lock_id
from tracecat.logger import logger

EVENT_QUEUE_MIGRATION_LOCK_NAMESPACE = "tracecat:alembic:event_queue:migrations:v1"
EVENT_QUEUE_MIGRATION_LOCK_ID = migration_advisory_lock_id(
    EVENT_QUEUE_MIGRATION_LOCK_NAMESPACE
)


def migrate(
    db_uri: str | None = None,
    *,
    alembic_config_path: Path | None = None,
) -> int:
    """Run ``alembic -c alembic_event_queue.ini upgrade head`` when configured.

    No-ops with an info log line and returns ``0`` when
    ``TRACECAT__EVENT_QUEUE_DB_URI`` is unset or blank.
    """
    if db_uri is not None:
        raw_uri = db_uri.strip()
    else:
        raw_uri = (
            os.environ["TRACECAT__EVENT_QUEUE_DB_URI"]
            if "TRACECAT__EVENT_QUEUE_DB_URI" in os.environ
            else (config.TRACECAT__EVENT_QUEUE_DB_URI or "")
        ).strip()

    if not raw_uri:
        logger.info(
            "TRACECAT__EVENT_QUEUE_DB_URI is not set; skipping event queue migrations"
        )
        return 0

    normalized_uri = normalize_event_queue_db_uri(raw_uri, driver="psycopg")
    cfg = build_alembic_config(alembic_config_path)
    cfg.attributes[EVENT_QUEUE_DB_URI_ATTRIBUTE] = normalized_uri
    alembic_command.upgrade(cfg, "head")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m tracecat.db.event_queue``."""
    parser = argparse.ArgumentParser(
        prog="python -m tracecat.db.event_queue",
        description="Event queue Postgres database management commands.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "migrate",
        help="Upgrade the event queue database to head when TRACECAT__EVENT_QUEUE_DB_URI is set.",
    )
    args = parser.parse_args(argv)
    if args.command == "migrate":
        return migrate()
    return 1
