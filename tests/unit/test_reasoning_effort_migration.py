"""Migration backfill and enable_thinking sync trigger for reasoning_effort."""

import importlib.util
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG

pytestmark = pytest.mark.usefixtures("db")

_TABLES = ("agent_preset", "agent_preset_version")


@pytest.fixture
def migration() -> ModuleType:
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/2264bbb355b2_add_reasoning_effort_to_agent_presets.py"
    )
    spec = importlib.util.spec_from_file_location("reasoning_effort_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def schema() -> Iterator[str]:
    """Pre-migration agent_preset and agent_preset_version tables in an isolated schema."""
    name = f"reasoning_effort_mig_{uuid.uuid4().hex[:12]}"
    admin = create_engine(TEST_DB_CONFIG.test_url_sync, poolclass=NullPool)
    with admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{name}"')
        for table in _TABLES:
            conn.exec_driver_sql(
                f'CREATE TABLE "{name}"."{table}" ('
                "id serial PRIMARY KEY, "
                "name text NOT NULL DEFAULT 'preset', "
                "enable_thinking boolean NOT NULL DEFAULT true"
                ")"
            )
        conn.exec_driver_sql(
            f'CREATE TABLE "{name}"."agent_catalog" ('
            "id serial PRIMARY KEY, "
            "model_name text NOT NULL"
            ")"
        )
    try:
        yield name
    finally:
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA "{name}" CASCADE')
        admin.dispose()


@pytest.fixture
def engine(schema: str) -> Iterator[Engine]:
    engine = create_engine(
        TEST_DB_CONFIG.test_url_sync,
        poolclass=NullPool,
        connect_args={"options": f"-csearch_path={schema} -clock_timeout=10s"},
    )
    yield engine
    engine.dispose()


@pytest.fixture
def connection(engine: Engine) -> Iterator[Connection]:
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            yield conn


@pytest.mark.parametrize("table", _TABLES)
def test_upgrade_backfills_and_trigger_syncs_raw_sql_writes(
    migration: ModuleType, connection: Connection, table: str
) -> None:
    # Existing rows prior to migration.
    existing_on = connection.execute(
        text(f"INSERT INTO {table} (enable_thinking) VALUES (true) RETURNING id")
    ).scalar_one()
    existing_off = connection.execute(
        text(f"INSERT INTO {table} (enable_thinking) VALUES (false) RETURNING id")
    ).scalar_one()

    migration.upgrade()

    def level_of(row_id: int) -> str | None:
        return connection.execute(
            text(f"SELECT reasoning_effort FROM {table} WHERE id = :id"),
            {"id": row_id},
        ).scalar_one()

    # Backfill maps true -> high, false -> off.
    assert level_of(existing_on) == "high"
    assert level_of(existing_off) == "off"

    # Old app INSERT omitting reasoning_effort agrees with backfill: false -> off, true -> high.
    old_insert_off = connection.execute(
        text(f"INSERT INTO {table} (enable_thinking) VALUES (false) RETURNING id")
    ).scalar_one()
    old_insert_on = connection.execute(
        text(f"INSERT INTO {table} (enable_thinking) VALUES (true) RETURNING id")
    ).scalar_one()
    assert level_of(old_insert_off) == "off"
    assert level_of(old_insert_on) == "high"

    # New app INSERT setting reasoning_effort explicitly keeps NULL (model default) and syncs off.
    new_insert_default = connection.execute(
        text(f"INSERT INTO {table} (reasoning_effort) VALUES (NULL) RETURNING id")
    ).scalar_one()
    new_insert_off = connection.execute(
        text(f"INSERT INTO {table} (reasoning_effort) VALUES ('off') RETURNING id")
    ).scalar_one()
    assert connection.execute(
        text(f"SELECT enable_thinking, reasoning_effort FROM {table} WHERE id = :id"),
        {"id": new_insert_default},
    ).one() == (True, None)
    assert connection.execute(
        text(f"SELECT enable_thinking, reasoning_effort FROM {table} WHERE id = :id"),
        {"id": new_insert_off},
    ).one() == (False, "off")

    # Old app UPDATE flipping enable_thinking true -> false sets off.
    connection.execute(
        text(f"UPDATE {table} SET enable_thinking = false WHERE id = :id"),
        {"id": old_insert_on},
    )
    assert level_of(old_insert_on) == "off"

    # Old app UPDATE flipping enable_thinking false -> true sets high.
    connection.execute(
        text(f"UPDATE {table} SET enable_thinking = true WHERE id = :id"),
        {"id": old_insert_on},
    )
    assert level_of(old_insert_on) == "high"

    # New app UPDATE changing reasoning_effort syncs enable_thinking in reverse.
    connection.execute(
        text(f"UPDATE {table} SET reasoning_effort = 'off' WHERE id = :id"),
        {"id": old_insert_on},
    )
    assert connection.execute(
        text(f"SELECT enable_thinking, reasoning_effort FROM {table} WHERE id = :id"),
        {"id": old_insert_on},
    ).one() == (False, "off")

    # New app UPDATE resetting reasoning_effort to NULL (model default) sets enable_thinking = true.
    connection.execute(
        text(f"UPDATE {table} SET reasoning_effort = NULL WHERE id = :id"),
        {"id": old_insert_off},
    )
    assert connection.execute(
        text(f"SELECT enable_thinking, reasoning_effort FROM {table} WHERE id = :id"),
        {"id": old_insert_off},
    ).one() == (True, None)

    # Old app no-op UPDATE keeping enable_thinking = true preserves NULL.
    connection.execute(
        text(
            f"UPDATE {table} SET name = 'renamed', enable_thinking = true WHERE id = :id"
        ),
        {"id": old_insert_off},
    )
    assert level_of(old_insert_off) is None

    # Downgrade cleanly removes the column, triggers, and function.
    migration.downgrade()
    has_column = connection.execute(
        text(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :table AND column_name = 'reasoning_effort'"
        ),
        {"table": table},
    ).scalar_one()
    assert has_column == 0


def test_upgrade_adds_and_downgrade_drops_catalog_model_match_columns(
    migration: ModuleType, connection: Connection
) -> None:
    migration.upgrade()

    def catalog_match_columns() -> set[str]:
        rows = connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'agent_catalog' "
                "AND column_name IN ('matched_base_model', 'matched_base_model_source')"
            )
        ).scalars()
        return set(rows.all())

    assert catalog_match_columns() == {
        "matched_base_model",
        "matched_base_model_source",
    }

    migration.downgrade()
    assert catalog_match_columns() == set()
