"""Alembic migration environment for the separate event queue Postgres database."""

from __future__ import annotations

import logging
import os
from logging.config import fileConfig

import alembic_postgresql_enum
from sqlalchemy import engine_from_config, make_url, pool, text
from sqlalchemy.engine import Connection

from alembic import context
from tracecat.db.event_queue import models  # noqa: F401
from tracecat.db.event_queue.engine import (
    EVENT_QUEUE_DB_URI_ATTRIBUTE,
    normalize_event_queue_db_uri,
)
from tracecat.db.event_queue.migrate import EVENT_QUEUE_MIGRATION_LOCK_ID
from tracecat.db.rls import enable_migration_rls_bypass
from tracecat.db.roles import MIGRATION_SEARCH_PATH, pin_migration_search_path

alembic_postgresql_enum.set_configuration(
    alembic_postgresql_enum.Config(
        add_type_ignore=True,
    )
)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = models.EventQueueBase.metadata


def include_object(
    _object: object,
    name: str | None,
    type_: str,
    reflected: bool,
    _compare_to: object,
) -> bool:
    """Keep ``alembic_version`` out of autogenerate diffs when schema-qualified."""
    return not (type_ == "table" and reflected and name == "alembic_version")


def _resolve_db_uri() -> str:
    raw_uri = (
        config.attributes.get(EVENT_QUEUE_DB_URI_ATTRIBUTE)
        or config.get_main_option("sqlalchemy.url")
        or os.getenv("TRACECAT__EVENT_QUEUE_DB_URI")
        or ""
    )
    if not isinstance(raw_uri, str) or not raw_uri.strip():
        raise RuntimeError(
            "TRACECAT__EVENT_QUEUE_DB_URI must be set to run event queue migrations"
        )
    return normalize_event_queue_db_uri(raw_uri, driver="psycopg")


def _acquire_advisory_lock(connection: Connection) -> bool:
    if connection.dialect.name != "postgresql":
        return False
    connection.execute(
        text("SELECT pg_advisory_lock(:lock_id)"),
        {"lock_id": EVENT_QUEUE_MIGRATION_LOCK_ID},
    )
    return True


def _release_advisory_lock(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    connection.execute(
        text("SELECT pg_advisory_unlock(:lock_id)"),
        {"lock_id": EVENT_QUEUE_MIGRATION_LOCK_ID},
    )


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = _resolve_db_uri()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        include_object=include_object,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema="public",
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    db_uri = _resolve_db_uri()
    uri_options = make_url(db_uri).query.get("options")
    operator_options = (
        uri_options if isinstance(uri_options, str) else os.getenv("PGOPTIONS", "")
    )
    connectable = engine_from_config(
        configuration=config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        url=db_uri,
        connect_args={
            "options": f"{operator_options} -c search_path={MIGRATION_SEARCH_PATH}".strip()
        },
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=include_object,
            version_table_schema="public",
        )
        pin_migration_search_path(connection)
        # Event queue tables FORCE RLS; migrations must see every row.
        enable_migration_rls_bypass(connection)

        has_advisory_lock = _acquire_advisory_lock(connection)
        try:
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if has_advisory_lock:
                try:
                    _release_advisory_lock(connection)
                except Exception:
                    logging.exception(
                        "Failed to release event queue Alembic advisory lock; continuing cleanup"
                    )


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
