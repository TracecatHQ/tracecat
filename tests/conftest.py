import asyncio
import importlib
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from dotenv import dotenv_values, load_dotenv

# Set test defaults BEFORE importing tracecat modules so config reads them.
# test_workflows.py was written when we returned the full context by default.
os.environ.setdefault("TRACECAT__WORKFLOW_RETURN_STRATEGY", "context")
os.environ.setdefault(
    "TRACECAT__SERVICE_KEY",
    dotenv_values(Path(__file__).resolve().parents[1] / ".env").get(
        "TRACECAT__SERVICE_KEY"
    )
    or "test-service-key",
)

import aioboto3
import pytest
import redis
import tracecat_registry.integrations.aws_boto3 as boto3_module
from minio import Minio
from minio.error import S3Error
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from temporalio.client import Client
from temporalio.worker import Worker

from tests.database import TEST_DB_CONFIG
from tests.support.executor_backend import TestBackend
from tracecat import config
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import (
    ADMIN_SCOPES,
    ORG_ADMIN_SCOPES,
    SERVICE_PRINCIPAL_SCOPES,
)
from tracecat.contexts import ctx_role
from tracecat.db.engine import (
    get_async_auth_engine,
    get_async_engine,
    get_async_session_context_manager,
    reset_async_engine,
)
from tracecat.db.models import (
    Base,
    Organization,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    Workspace,
)
from tracecat.db.tenant_rls import (
    disable_org_optional_workspace_table_rls,
    disable_workspace_table_rls,
    enable_org_optional_workspace_table_rls,
    enable_workspace_table_rls,
)
from tracecat.dsl.action import DSLActivities, shutdown_run_sync_loop
from tracecat.dsl.client import get_temporal_client
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.worker import get_activities, new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.executor import backends as executor_backends
from tracecat.executor.backends import ExecutorBackend
from tracecat.executor.enums import ExecutorBackendType
from tracecat.logger import logger
from tracecat.registry.repositories.schemas import RegistryRepositoryCreate
from tracecat.registry.repositories.service import RegistryReposService
from tracecat.secrets import secrets_manager
from tracecat.tiers import defaults as tier_defaults
from tracecat.tiers.access import invalidate_org_entitlement_cache
from tracecat.workspaces.service import WorkspaceService

# Test-specific organization ID (not UUID(0) since we removed that default)
# This UUID is deterministic across test runs for fixture seeding
TEST_ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")

# Worker-specific configuration for pytest-xdist parallel execution
# Get xdist worker ID, defaults to "master" if not using xdist
WORKER_ID = os.environ.get("PYTEST_XDIST_WORKER", "master")
ACTION_GATEWAY_TEST_SOCKET = (
    Path("/tmp") / f"tracecat-action-gateway-{os.getpid()}-{WORKER_ID}.sock"
)

# Generate worker-specific port offsets
# master = 0, gw0 = 0, gw1 = 1, gw2 = 2, etc.
if WORKER_ID == "master":
    WORKER_OFFSET = 0
else:
    # Extract number from "gwN" format
    WORKER_OFFSET = int(WORKER_ID.replace("gw", ""))

MAX_AUTO_XDIST_WORKERS = 15


@pytest.hookimpl(tryfirst=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Cap auto xdist workers to the Redis DBs reserved for tests."""
    del config
    requested = os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS")
    if requested is not None:
        try:
            return min(int(requested), MAX_AUTO_XDIST_WORKERS)
        except ValueError:
            pass
    return min(os.cpu_count() or 1, MAX_AUTO_XDIST_WORKERS)


# Port configuration - reads from environment for worktree cluster support
# Default ports are for cluster 1, override with PG_PORT, TEMPORAL_PORT, MINIO_PORT, REDIS_PORT


MCP_TOKEN_REVOKER_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "c4e8a2f6d9b1_revoke_mcp_refresh_tokens_on_any_granted_org.py"
)


_MIGRATIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"
# Migrations whose database trigger keeps a kind's ``trigger`` row in step with
# its settings table: ``(migration_path, trigger_name, table_name)``.
TRIGGER_SYNC_MIGRATIONS = (
    (
        _MIGRATIONS / "61ebd010e726_link_schedules_to_triggers.py",
        "trg_schedule_trigger_sync",
        "schedule",
    ),
    (
        _MIGRATIONS / "fa8c621ea06a_link_webhooks_to_triggers.py",
        "trg_webhook_trigger_sync",
        "webhook",
    ),
    (
        _MIGRATIONS / "9620041994d1_link_case_triggers_to_triggers.py",
        "trg_case_trigger_trigger_sync",
        "case_trigger",
    ),
    (
        _MIGRATIONS / "9ee742b54399_add_table_triggers.py",
        "trg_table_trigger_sync",
        "table_trigger",
    ),
)


def _trigger_installed(conn: Any, trigger_name: str, table_name: str) -> bool:
    """Whether an enabled non-internal trigger exists on ``public.<table_name>``.

    Rerunning ``DROP TRIGGER`` / ``CREATE TRIGGER`` takes ``AccessExclusiveLock``
    on the table, which deadlocks against other xdist workers running DML on
    the shared ``postgres`` database.
    """
    return bool(
        conn.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_trigger t
                    JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relname = :table_name
                      AND t.tgname = :trigger_name
                      AND NOT t.tgisinternal
                      AND t.tgenabled = 'O'
                )
                """
            ),
            {"table_name": table_name, "trigger_name": trigger_name},
        ).scalar_one()
    )


TABLE_ROW_CHANGES_MIGRATION = _MIGRATIONS / "ac95f89a8d1d_add_table_row_changes.py"
AGENT_USAGE_MIGRATION = _MIGRATIONS / "c4e7a2d91b05_add_agent_usage_ledger.py"
REASONING_EFFORT_SYNC_MIGRATION = (
    _MIGRATIONS / "2264bbb355b2_add_reasoning_effort_and_catalog_match.py"
)
AGENT_USAGE_COUNTERS_MIGRATION = (
    _MIGRATIONS / "d7f3b8c2a194_add_agent_usage_counters.py"
)
AGENT_BUDGET_RESERVATIONS_MIGRATION = (
    _MIGRATIONS / "7914c14867ea_add_agent_budget_reservations.py"
)


def _install_partitioned_table(
    conn: Any,
    *,
    table: str,
    migration_path: Path,
    enable_rls: Callable[[str], str],
    disable_rls: Callable[[str], str],
) -> None:
    """Install the policy, partitions and partition function of a partitioned table.

    ``create_all`` makes the partitioned parent; the SQL comes from the
    migration that defines the rest, as for the MCP token revoker below.
    Skipped once the partition function exists: rerunning the DDL takes
    exclusive locks that deadlock with tests writing rows in another process
    against the same database.
    """
    installed = conn.execute(
        text(
            f"SELECT to_regprocedure("
            f"'public.maintain_{table}_partitions(integer, integer)') IS NOT NULL"
        )
    ).scalar_one()
    if installed:
        return
    spec = importlib.util.spec_from_file_location(migration_path.stem, migration_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {migration_path}")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    # The parent's policy, as the migration installs it; dropped first in case
    # an earlier setup stopped partway.
    conn.execute(text(disable_rls(table)))
    conn.execute(text(enable_rls(table)))
    conn.execute(text(migration.DEFAULT_PARTITION_SQL))
    conn.execute(text(migration.PARTITION_FUNCTION_SQL))
    conn.execute(text(migration.PARTITION_FUNCTION_PRIVILEGES_SQL))
    conn.execute(text(migration.CREATE_PARTITIONS_SQL))


def _install_partitioned_tables(conn: Any) -> None:
    _install_partitioned_table(
        conn,
        table="table_row_change",
        migration_path=TABLE_ROW_CHANGES_MIGRATION,
        enable_rls=enable_workspace_table_rls,
        disable_rls=disable_workspace_table_rls,
    )
    _install_partitioned_table(
        conn,
        table="agent_usage_event",
        migration_path=AGENT_USAGE_MIGRATION,
        enable_rls=enable_org_optional_workspace_table_rls,
        disable_rls=disable_org_optional_workspace_table_rls,
    )


def _install_reasoning_effort_sync(conn: Any) -> None:
    """Install the bidirectional reasoning_effort <-> enable_thinking trigger from its migration."""
    spec = importlib.util.spec_from_file_location(
        REASONING_EFFORT_SYNC_MIGRATION.stem, REASONING_EFFORT_SYNC_MIGRATION
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {REASONING_EFFORT_SYNC_MIGRATION}")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    conn.execute(text(migration.SYNC_FUNCTION_SQL))
    for table in migration.SYNC_TABLES:
        if not _trigger_installed(conn, migration.SYNC_NAME, table):
            conn.execute(
                text(
                    f"CREATE TRIGGER {migration.SYNC_NAME} "
                    f"BEFORE INSERT OR UPDATE ON {table} "
                    f"FOR EACH ROW EXECUTE FUNCTION {migration.SYNC_NAME}()"
                )
            )


def _install_agent_usage_functions(conn: Any) -> None:
    """Install the session-root SQL helper, the ledger's rollup queue trigger and the budget functions."""
    spec = importlib.util.spec_from_file_location(
        AGENT_USAGE_COUNTERS_MIGRATION.stem, AGENT_USAGE_COUNTERS_MIGRATION
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {AGENT_USAGE_COUNTERS_MIGRATION}")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    conn.execute(text(migration.SESSION_ROOT_FUNCTION_SQL))
    conn.execute(text(migration.PENDING_TRIGGER_FUNCTION_SQL))
    if not _trigger_installed(
        conn, "trg_agent_usage_event_queue_rollup", "agent_usage_event"
    ):
        conn.execute(text(migration.PENDING_TRIGGER_SQL))
    budget_spec = importlib.util.spec_from_file_location(
        AGENT_BUDGET_RESERVATIONS_MIGRATION.stem, AGENT_BUDGET_RESERVATIONS_MIGRATION
    )
    if budget_spec is None or budget_spec.loader is None:
        raise RuntimeError(f"Unable to load {AGENT_BUDGET_RESERVATIONS_MIGRATION}")
    budget_migration = importlib.util.module_from_spec(budget_spec)
    budget_spec.loader.exec_module(budget_migration)
    for function_sql in budget_migration.BUDGET_FUNCTIONS_SQL:
        conn.execute(text(function_sql))


def _install_trigger_sync(conn: Any) -> None:
    """Install the production triggers that keep trigger rows in step.

    One per trigger kind with its own settings table (schedules, webhooks,
    case triggers, table triggers).
    The SQL comes from the migrations that define them, as for the MCP token
    revoker below. Skipped once each trigger exists so parallel xdist workers
    do not take ``AccessExclusiveLock`` on live tables in the shared database.
    """
    for path, trigger_name, table_name in TRIGGER_SYNC_MIGRATIONS:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load {path}")
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        # Updating the function body takes no table AccessExclusiveLock; only
        # skip DROP/CREATE TRIGGER once the enabled trigger is present.
        conn.execute(text(migration.SYNC_FUNCTION_SQL))
        if not _trigger_installed(conn, trigger_name, table_name):
            conn.execute(text(migration.DROP_SYNC_TRIGGER_SQL))
            conn.execute(text(migration.SYNC_TRIGGER_SQL))


def _install_membership_token_revoker(conn: Any) -> None:
    """Install the production trigger that revokes MCP tokens on member removal.

    The function SQL comes from the migration that defines it, so tests cannot
    drift from what deployments run. Trigger recreation is skipped once
    installed to avoid taking ``AccessExclusiveLock`` against concurrent xdist
    workers.
    """
    spec = importlib.util.spec_from_file_location(
        "mcp_token_revoker_migration", MCP_TOKEN_REVOKER_MIGRATION
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {MCP_TOKEN_REVOKER_MIGRATION}")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    conn.execute(text(migration.REVOKER_FUNCTION_SQL))
    conn.execute(text(migration.REVOKER_PRIVILEGES_SQL))
    if not _trigger_installed(
        conn,
        "trg_organization_membership_revoke_mcp_tokens",
        "organization_membership",
    ):
        conn.execute(
            text(
                "DROP TRIGGER IF EXISTS trg_organization_membership_revoke_mcp_tokens "
                "ON organization_membership"
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER trg_organization_membership_revoke_mcp_tokens
                AFTER DELETE ON organization_membership
                FOR EACH ROW
                EXECUTE FUNCTION revoke_mcp_tokens_on_membership_delete()
                """
            )
        )


def _install_case_number_allocator(conn: Any) -> None:
    """Mirror the production trigger used to allocate workspace-local case numbers."""
    conn.execute(
        text(
            """
            CREATE OR REPLACE FUNCTION assign_workspace_case_number()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                IF NEW.case_number IS NULL THEN
                    UPDATE workspace
                    SET last_case_number = last_case_number + 1
                    WHERE id = NEW.workspace_id
                    RETURNING last_case_number INTO NEW.case_number;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION
                            'Workspace % not found while allocating case number',
                            NEW.workspace_id;
                    END IF;
                ELSIF NEW.case_number > 0 THEN
                    UPDATE workspace
                    SET last_case_number = NEW.case_number
                    WHERE id = NEW.workspace_id
                      AND last_case_number < NEW.case_number;

                    IF NOT FOUND THEN
                        PERFORM 1 FROM workspace WHERE id = NEW.workspace_id;
                        IF NOT FOUND THEN
                            RAISE EXCEPTION
                                'Workspace % not found while allocating case number',
                                NEW.workspace_id;
                        END IF;
                    END IF;
                ELSE
                    PERFORM 1 FROM workspace WHERE id = NEW.workspace_id;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION
                            'Workspace % not found while deferring case number allocation',
                            NEW.workspace_id;
                    END IF;
                END IF;

                RETURN NEW;
            END;
            $$;
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE OR REPLACE FUNCTION require_assigned_workspace_case_number()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM "case"
                    WHERE id = NEW.id
                      AND case_number <= 0
                ) THEN
                    RAISE EXCEPTION 'Case number must be assigned before commit'
                        USING ERRCODE = '23514';
                END IF;

                RETURN NULL;
            END;
            $$;
            """
        )
    )
    if not _trigger_installed(conn, "trg_case_require_assigned_number", "case"):
        conn.execute(
            text('DROP TRIGGER IF EXISTS trg_case_require_assigned_number ON "case"')
        )
        conn.execute(
            text(
                """
                CREATE CONSTRAINT TRIGGER trg_case_require_assigned_number
                AFTER INSERT OR UPDATE OF case_number ON "case"
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW
                WHEN (NEW.case_number <= 0)
                EXECUTE FUNCTION require_assigned_workspace_case_number()
                """
            )
        )
    if not _trigger_installed(conn, "trg_case_assign_workspace_case_number", "case"):
        conn.execute(
            text(
                'DROP TRIGGER IF EXISTS trg_case_assign_workspace_case_number ON "case"'
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER trg_case_assign_workspace_case_number
                BEFORE INSERT ON "case"
                FOR EACH ROW
                EXECUTE FUNCTION assign_workspace_case_number()
                """
            )
        )


def _lock_test_db_setup(conn: Any, db_uri: str) -> None:
    """Serialize shared test DB setup across xdist workers."""
    db_name = make_url(db_uri).database or "postgres"
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
        {"lock_key": f"tests:db-setup:{db_name}"},
    )


def _get_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_http_ok(url: str, *, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                if 200 <= response.getcode() < 300:
                    return
        except Exception as exc:
            last_error = exc
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {url}: {last_error}")


PG_PORT = int(os.environ.get("PG_PORT", "5432"))
TEMPORAL_PORT = int(os.environ.get("TEMPORAL_PORT", "7233"))
MINIO_PORT = int(os.environ.get("MINIO_PORT", "9000"))
REDIS_PORT = int(os.environ.get("REDIS_PORT", "6379"))
MINIO_WORKFLOW_BUCKET = "test-tracecat-workflow"

# Worker-specific task queues for pytest-xdist isolation
# Each xdist worker uses different queues to avoid workflow conflicts
TEMPORAL_TASK_QUEUE = f"tracecat-task-queue-{WORKER_ID}"
EXECUTOR_TASK_QUEUE = f"shared-action-queue-{WORKER_ID}"
AGENT_TASK_QUEUE = f"shared-agent-queue-{WORKER_ID}"

# Detect if running inside Docker container by checking for /.dockerenv file
# This is more reliable than checking env vars like REDIS_URL, which may be
# loaded from .env by load_dotenv() even when running on the host
IN_DOCKER = os.path.exists("/.dockerenv")


def _minio_credentials() -> tuple[str, str]:
    load_dotenv()
    access_key = (
        os.environ.get("AWS_ACCESS_KEY_ID")
        or os.environ.get("MINIO_ROOT_USER")
        or "minio"
    )
    secret_key = (
        os.environ.get("AWS_SECRET_ACCESS_KEY")
        or os.environ.get("MINIO_ROOT_PASSWORD")
        or "password"
    )
    return access_key, secret_key


# ---------------------------------------------------------------------------
# Redis test configuration
# ---------------------------------------------------------------------------

# Worker-specific Redis database number for pytest-xdist isolation.
# Reserve DB 0 for dockerized services started by integration tests (api/worker),
# and run pytest against DBs 1-15 to avoid clobbering app streams/groups.
REDIS_DB = (WORKER_OFFSET % 15) + 1

# Redis URL - use Docker hostname when inside container, localhost otherwise
# Ignore REDIS_URL from .env as it contains Docker-internal hostname
REDIS_HOST = "redis" if IN_DOCKER else "localhost"
REDIS_URL = f"redis://{REDIS_HOST}:{REDIS_PORT}"


# ---------------------------------------------------------------------------
# Redis fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def redis_server():
    """Verify Redis is available via docker-compose.

    Redis should be started externally via:
    - CI: docker-compose in workflow
    - Local: `just dev` or `docker-compose up`

    Each pytest-xdist worker uses a different Redis database number
    to ensure test isolation during parallel execution.
    """
    # Append worker-specific database number for isolation
    worker_redis_url = f"{REDIS_URL}/{REDIS_DB}"
    client = redis.Redis.from_url(worker_redis_url)
    for _ in range(30):
        try:
            if client.ping():
                logger.info(
                    f"Redis available at {worker_redis_url} (worker={WORKER_ID})"
                )
                # Set REDIS_URL with worker-specific database for isolation
                os.environ["REDIS_URL"] = worker_redis_url
                yield
                return
        except Exception:
            time.sleep(1)

    pytest.fail(
        f"Redis not available at {REDIS_URL}. "
        "Start it with: docker-compose -f docker-compose.dev.yml up -d redis"
    )


@pytest.fixture(autouse=True, scope="function")
def clean_redis_db(redis_server):
    """Flush Redis before every test function to guarantee isolation.

    Uses worker-specific database to avoid affecting other xdist workers.
    """
    client = redis.Redis.from_url(os.environ["REDIS_URL"])
    client.flushdb()
    yield
    client.flushdb()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True, scope="function")
def clear_ctx_role_context() -> Iterator[None]:
    """Ensure ctx_role does not leak across tests."""
    ctx_role.set(None)
    yield
    ctx_role.set(None)


@pytest.fixture(autouse=True, scope="function")
def shutdown_shared_run_sync_loop() -> Iterator[None]:
    """Shut down the shared sync-activity I/O loop and its cached S3 client between tests."""
    yield
    shutdown_run_sync_loop()


@pytest.fixture(autouse=True, scope="session")
def monkeysession(request: pytest.FixtureRequest):
    mpatch = pytest.MonkeyPatch()
    yield mpatch
    mpatch.undo()


@pytest.fixture(autouse=True, scope="function")
async def test_db_engine():
    """Ensure a fresh async engine for each test.

    This fixture creates a new engine for each test function and disposes it
    after the test completes. This ensures connections are properly cleaned up
    and don't hold references to closed event loops when using pytest-xdist.
    """
    engine = get_async_engine()
    auth_engine = get_async_auth_engine()
    try:
        yield engine
    finally:
        for eng in (engine, auth_engine):
            try:
                await eng.dispose()
            except Exception as e:
                logger.warning(f"Error disposing engine: {e}")
        # Reset the globals so next test gets fresh engines
        reset_async_engine()


@pytest.fixture(scope="session")
def db() -> Iterator[None]:
    """Session-scoped fixture to create and teardown test database using sync SQLAlchemy."""

    default_engine = create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT"
    )

    termination_query = text(
        f"""
        SELECT pg_terminate_backend(pg_stat_activity.pid)
        FROM pg_stat_activity
        WHERE pg_stat_activity.datname = '{TEST_DB_CONFIG.test_db_name}'
        AND pid <> pg_backend_pid();
        """
    )

    test_engine: Any = None
    try:
        with default_engine.connect() as conn:
            # Terminate existing connections
            conn.execute(termination_query)
            # Create test database
            conn.execute(text(f'CREATE DATABASE "{TEST_DB_CONFIG.test_db_name}"'))
            logger.info("Created test database")

        # Create sync engine for test db
        test_engine = create_engine(TEST_DB_CONFIG.test_url_sync)
        with test_engine.begin() as conn:
            logger.info("Creating all tables")
            # Each isolated test database needs its own extension registration.
            conn.execute(
                text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            )
            Base.metadata.create_all(conn)
            _install_case_number_allocator(conn)
            _install_membership_token_revoker(conn)
            _install_reasoning_effort_sync(conn)
            _install_trigger_sync(conn)
            _install_partitioned_tables(conn)
            _install_agent_usage_functions(conn)
        yield
    finally:
        if test_engine is not None:
            test_engine.dispose()
        # # Cleanup - reconnect to system db to drop test db
        with default_engine.begin() as conn:
            conn.execute(termination_query)
            conn.execute(
                text(f'DROP DATABASE IF EXISTS "{TEST_DB_CONFIG.test_db_name}"')
            )
        logger.info("Dropped test database")
        default_engine.dispose()


@pytest.fixture(autouse=True, scope="session")
def default_org(db: None, env_sandbox: None) -> Iterator[None]:
    """Session-scoped fixture to create the default organization.

    This is required by tests that use the test_workspace fixture or any service
    that relies on the default organization existing in the database.

    Uses sync SQLAlchemy to avoid event loop conflicts with async fixtures.
    """
    from sqlalchemy.orm import Session

    def _seed_default_org(sync_db_uri: str) -> None:
        # Use sync engine to avoid event loop conflicts.
        sync_db_uri = sync_db_uri.replace("+asyncpg", "+psycopg")
        sync_engine = create_engine(sync_db_uri)

        # Ensure schema exists for service sessions that target the default DB.
        with sync_engine.begin() as conn:
            _lock_test_db_setup(conn, sync_db_uri)
            Base.metadata.create_all(conn)
            _install_case_number_allocator(conn)
            _install_membership_token_revoker(conn)
            _install_reasoning_effort_sync(conn)
            _install_trigger_sync(conn)
            _install_partitioned_tables(conn)
            _install_agent_usage_functions(conn)

        with Session(sync_engine) as session:
            base_org_slug = f"test-org-{TEST_ORG_ID.hex[:8]}"
            org_slug = base_org_slug

            insert_org_stmt = text(
                """
                INSERT INTO organization (id, name, slug, is_active, created_at, updated_at)
                VALUES (
                    :org_id,
                    'Test Organization',
                    :org_slug,
                    true,
                    now(),
                    now()
                )
                ON CONFLICT (id) DO NOTHING
                """
            )

            def _slug_owner(slug: str) -> str | None:
                owner = session.execute(
                    text("SELECT id FROM organization WHERE slug = :slug"),
                    {"slug": slug},
                ).scalar_one_or_none()
                return str(owner) if owner is not None else None

            def _insert_org(slug: str) -> None:
                session.execute(
                    insert_org_stmt,
                    {
                        "org_id": str(TEST_ORG_ID),
                        "org_slug": slug,
                    },
                )
                session.commit()

            existing_slug_owner = _slug_owner(base_org_slug)

            # Handle stale/shared DB state where the canonical slug already exists
            # with a different org ID (for example from previous CI runs).
            if existing_slug_owner is not None and str(existing_slug_owner) != str(
                TEST_ORG_ID
            ):
                fallback_slug = f"{base_org_slug}-{TEST_DB_CONFIG.test_db_name[:8]}"
                logger.warning(
                    "Default test org slug is already in use by another org; "
                    "using fallback slug",
                    org_id=str(TEST_ORG_ID),
                    existing_slug_owner=str(existing_slug_owner),
                    fallback_slug=fallback_slug,
                )
                org_slug = fallback_slug

            try:
                _insert_org(org_slug)
            except IntegrityError:
                # Handle select->insert races where another session claims the canonical
                # slug after our pre-check and before our insert/commit.
                session.rollback()
                existing_slug_owner = _slug_owner(base_org_slug)
                if existing_slug_owner is not None and existing_slug_owner != str(
                    TEST_ORG_ID
                ):
                    fallback_slug = f"{base_org_slug}-{TEST_DB_CONFIG.test_db_name[:8]}"
                    logger.warning(
                        "Default test org slug became occupied during insert; "
                        "retrying with fallback slug",
                        org_id=str(TEST_ORG_ID),
                        existing_slug_owner=existing_slug_owner,
                        fallback_slug=fallback_slug,
                    )
                    _insert_org(fallback_slug)
                else:
                    # If the canonical org now exists (likely inserted concurrently),
                    # this fixture's intent is satisfied; re-raise otherwise.
                    org_exists = session.execute(
                        text("SELECT 1 FROM organization WHERE id = :org_id"),
                        {"org_id": str(TEST_ORG_ID)},
                    ).scalar_one_or_none()
                    if org_exists is None:
                        raise

        sync_engine.dispose()

    # Seed both the per-test database and the default engine DB (used by services via with_session()).
    target_uris = {TEST_DB_CONFIG.test_url_sync, config.TRACECAT__DB_URI}
    for uri in sorted(target_uris):
        _seed_default_org(uri)

    yield
    # No cleanup needed - the database is dropped at the end of the session


@pytest.fixture(scope="session")
def registry_version_with_manifest(default_org: None) -> Iterator[None]:
    """Session-scoped fixture to create a RegistryVersion with manifest for core actions.

    This enables versioned action resolution in workflow tests. The manifest includes
    core actions like core.transform.reshape, core.http_request, etc.

    NOTE: This fixture is NOT autouse - only tests that need action resolution from
    the database should depend on it. Tests that create their own manifests via
    create_manifest_for_actions() or use mocked RegistryLock objects do not need this.

    Uses sync SQLAlchemy to avoid event loop conflicts with async fixtures.
    """
    from sqlalchemy.orm import Session

    from tracecat.db.models import RegistryRepository, RegistryVersion

    def _seed_registry_version(sync_db_uri: str) -> None:
        # Use sync engine to avoid event loop conflicts.
        sync_db_uri = sync_db_uri.replace("+asyncpg", "+psycopg")
        sync_engine = create_engine(sync_db_uri)

        with Session(sync_engine) as session:
            # Create a registry repository for core actions
            origin = "tracecat_registry"
            repo = session.scalar(
                select(RegistryRepository).where(
                    RegistryRepository.organization_id == TEST_ORG_ID,
                    RegistryRepository.origin == origin,
                )
            )
            if repo is None:
                repo = RegistryRepository(
                    organization_id=TEST_ORG_ID,
                    origin=origin,
                )
                session.add(repo)
                try:
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    repo = session.scalar(
                        select(RegistryRepository).where(
                            RegistryRepository.organization_id == TEST_ORG_ID,
                            RegistryRepository.origin == origin,
                        )
                    )
                    if repo is None:
                        raise
                else:
                    session.refresh(repo)

            # Create manifest with core actions used in tests
            manifest_actions = {}

            # Core transform actions
            core_transform_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.transform",
                "name": "reshape",
            }
            manifest_actions["core.transform.reshape"] = {
                "namespace": "core.transform",
                "name": "reshape",
                "action_type": "udf",
                "description": "Reshapes the input value to the output",
                "interface": {"expects": {}, "returns": None},
                "implementation": core_transform_impl,
            }

            # core.http_request
            http_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.http",
                "name": "http_request",
            }
            manifest_actions["core.http_request"] = {
                "namespace": "core",
                "name": "http_request",
                "action_type": "udf",
                "description": "Make an HTTP request",
                "interface": {"expects": {}, "returns": None},
                "implementation": http_impl,
            }

            # core.workflow.execute
            wf_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.workflow",
                "name": "execute",
            }
            manifest_actions["core.workflow.execute"] = {
                "namespace": "core.workflow",
                "name": "execute",
                "action_type": "udf",
                "description": "Execute a child workflow",
                "interface": {"expects": {}, "returns": None},
                "implementation": wf_impl,
            }

            # core.transform.filter
            filter_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.transform",
                "name": "filter",
            }
            manifest_actions["core.transform.filter"] = {
                "namespace": "core.transform",
                "name": "filter",
                "action_type": "udf",
                "description": "Filter a collection",
                "interface": {"expects": {}, "returns": None},
                "implementation": filter_impl,
            }

            # core.transform.transform (alias for reshape in some tests)
            transform_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.transform",
                "name": "reshape",
            }
            manifest_actions["core.transform.transform"] = {
                "namespace": "core.transform",
                "name": "transform",
                "action_type": "udf",
                "description": "Transform data",
                "interface": {"expects": {}, "returns": None},
                "implementation": transform_impl,
            }

            # core.send_email (used in some template tests)
            email_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.email",
                "name": "send_email",
            }
            manifest_actions["core.send_email"] = {
                "namespace": "core",
                "name": "send_email",
                "action_type": "udf",
                "description": "Send an email",
                "interface": {"expects": {}, "returns": None},
                "implementation": email_impl,
            }

            # core.cases.create_case
            create_case_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.cases",
                "name": "create_case",
            }
            manifest_actions["core.cases.create_case"] = {
                "namespace": "core.cases",
                "name": "create_case",
                "action_type": "udf",
                "description": "Create a case",
                "interface": {"expects": {}, "returns": None},
                "implementation": create_case_impl,
            }

            # core.cases.create_task
            create_task_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.tasks",
                "name": "create_task",
            }
            manifest_actions["core.cases.create_task"] = {
                "namespace": "core.cases",
                "name": "create_task",
                "action_type": "udf",
                "description": "Create a case task",
                "default_title": "Create task",
                "display_group": "Cases",
                "interface": {"expects": {}, "returns": None},
                "implementation": create_task_impl,
            }

            # core.cases.get_case_metrics (case add-on gated)
            get_case_metrics_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.ee.durations",
                "name": "get_case_metrics",
            }
            manifest_actions["core.cases.get_case_metrics"] = {
                "namespace": "core.cases",
                "name": "get_case_metrics",
                "action_type": "udf",
                "description": "Get case metrics",
                "default_title": "Get case metrics",
                "display_group": "Cases",
                "interface": {"expects": {}, "returns": None},
                "implementation": get_case_metrics_impl,
                "options": {"required_entitlements": ["case_addons"]},
            }

            # ai.agent preset CRUD actions
            agent_preset_actions = {
                "create_preset": {
                    "description": "Create an agent preset",
                    "default_title": "Create agent preset",
                },
                "get_preset": {
                    "description": "Get an agent preset",
                    "default_title": "Get agent preset",
                },
                "list_presets": {
                    "description": "List agent presets",
                    "default_title": "List agent presets",
                },
                "update_preset": {
                    "description": "Update an agent preset",
                    "default_title": "Update agent preset",
                },
                "delete_preset": {
                    "description": "Delete an agent preset",
                    "default_title": "Delete agent preset",
                },
            }
            for action_name, metadata in agent_preset_actions.items():
                preset_impl = {
                    "type": "udf",
                    "url": origin,
                    "module": "tracecat_registry.core.presets",
                    "name": action_name,
                }
                manifest_actions[f"ai.agent.{action_name}"] = {
                    "namespace": "ai.agent",
                    "name": action_name,
                    "action_type": "udf",
                    "description": metadata["description"],
                    "default_title": metadata["default_title"],
                    "display_group": "Agent Presets",
                    "interface": {"expects": {}, "returns": None},
                    "implementation": preset_impl,
                    "options": {},
                }

            # core.table.lookup
            table_lookup_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.table",
                "name": "lookup",
            }
            manifest_actions["core.table.lookup"] = {
                "namespace": "core.table",
                "name": "lookup",
                "action_type": "udf",
                "description": "Lookup table value",
                "interface": {"expects": {}, "returns": None},
                "implementation": table_lookup_impl,
            }

            # core.table.insert
            table_insert_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.table",
                "name": "insert",
            }
            manifest_actions["core.table.insert"] = {
                "namespace": "core.table",
                "name": "insert",
                "action_type": "udf",
                "description": "Insert table row",
                "interface": {"expects": {}, "returns": None},
                "implementation": table_insert_impl,
            }

            # core.table.insert_row
            table_insert_row_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.table",
                "name": "insert_row",
            }
            manifest_actions["core.table.insert_row"] = {
                "namespace": "core.table",
                "name": "insert_row",
                "action_type": "udf",
                "description": "Insert a row into a table",
                "interface": {"expects": {}, "returns": None},
                "implementation": table_insert_row_impl,
            }

            # core.script.run_python
            script_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.script",
                "name": "run_python",
            }
            manifest_actions["core.script.run_python"] = {
                "namespace": "core.script",
                "name": "run_python",
                "action_type": "udf",
                "description": "Run a Python script",
                "interface": {"expects": {}, "returns": None},
                "implementation": script_impl,
            }

            # core.transform.map
            map_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.transform",
                "name": "map",
            }
            manifest_actions["core.transform.map"] = {
                "namespace": "core.transform",
                "name": "map",
                "action_type": "udf",
                "description": "Map over items",
                "interface": {"expects": {}, "returns": None},
                "implementation": map_impl,
            }

            # integrations.sinks.webhook
            webhook_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.integrations.sinks",
                "name": "webhook",
            }
            manifest_actions["integrations.sinks.webhook"] = {
                "namespace": "integrations.sinks",
                "name": "webhook",
                "action_type": "udf",
                "description": "Send webhook",
                "interface": {"expects": {}, "returns": None},
                "implementation": webhook_impl,
            }

            # core.transform.scatter (interface action)
            scatter_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.transform",
                "name": "scatter",
            }
            manifest_actions["core.transform.scatter"] = {
                "namespace": "core.transform",
                "name": "scatter",
                "action_type": "udf",
                "description": "Scatter collection into parallel streams",
                "interface": {"expects": {}, "returns": None},
                "implementation": scatter_impl,
            }

            # core.transform.gather (interface action)
            gather_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.transform",
                "name": "gather",
            }
            manifest_actions["core.transform.gather"] = {
                "namespace": "core.transform",
                "name": "gather",
                "action_type": "udf",
                "description": "Gather results from parallel streams",
                "interface": {"expects": {}, "returns": None},
                "implementation": gather_impl,
            }

            # core.loop.start (interface action)
            loop_start_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.loop",
                "name": "start",
            }
            manifest_actions["core.loop.start"] = {
                "namespace": "core.loop",
                "name": "start",
                "action_type": "udf",
                "description": "Open do-while loop scope",
                "interface": {"expects": {}, "returns": None},
                "implementation": loop_start_impl,
            }

            # core.loop.end (interface action)
            loop_end_impl = {
                "type": "udf",
                "url": origin,
                "module": "tracecat_registry.core.loop",
                "name": "end",
            }
            manifest_actions["core.loop.end"] = {
                "namespace": "core.loop",
                "name": "end",
                "action_type": "udf",
                "description": "Evaluate do-while loop condition",
                "interface": {"expects": {}, "returns": None},
                "implementation": loop_end_impl,
            }

            manifest = {"schema_version": "1.0", "actions": manifest_actions}

            # Create RegistryVersion with manifest
            version = "test-version"
            rv = session.scalar(
                select(RegistryVersion).where(
                    RegistryVersion.organization_id == TEST_ORG_ID,
                    RegistryVersion.repository_id == repo.id,
                    RegistryVersion.version == version,
                )
            )
            fake_tarball_uri = "s3://test/test.tar.gz"

            if rv is None:
                rv = RegistryVersion(
                    organization_id=TEST_ORG_ID,
                    repository_id=repo.id,
                    version=version,
                    manifest=manifest,
                    tarball_uri=fake_tarball_uri,
                )
                session.add(rv)
                try:
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    rv = session.scalar(
                        select(RegistryVersion).where(
                            RegistryVersion.organization_id == TEST_ORG_ID,
                            RegistryVersion.repository_id == repo.id,
                            RegistryVersion.version == version,
                        )
                    )
                    if rv is None:
                        raise
                else:
                    session.refresh(rv)
            else:
                rv.manifest = manifest
                rv.tarball_uri = fake_tarball_uri
                session.commit()

            # Set current_version_id on the repository for lock resolution
            repo.current_version_id = rv.id
            session.commit()

            logger.info(
                "Created registry version with manifest",
                extra={
                    "db_uri": sync_db_uri,
                    "version": version,
                    "num_actions": len(manifest_actions),
                },
            )

            # Also seed platform registry tables for platform-scoped resolution
            # The executor routes tracecat_registry origin to platform tables
            platform_repo = session.scalar(
                select(PlatformRegistryRepository).where(
                    PlatformRegistryRepository.origin == origin,
                )
            )
            if platform_repo is None:
                platform_repo = PlatformRegistryRepository(origin=origin)
                session.add(platform_repo)
                try:
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    platform_repo = session.scalar(
                        select(PlatformRegistryRepository).where(
                            PlatformRegistryRepository.origin == origin,
                        )
                    )
                    if platform_repo is None:
                        raise
                else:
                    session.refresh(platform_repo)

            platform_rv = session.scalar(
                select(PlatformRegistryVersion).where(
                    PlatformRegistryVersion.repository_id == platform_repo.id,
                    PlatformRegistryVersion.version == version,
                )
            )
            if platform_rv is None:
                platform_rv = PlatformRegistryVersion(
                    repository_id=platform_repo.id,
                    version=version,
                    manifest=manifest,
                    tarball_uri=fake_tarball_uri,
                )
                session.add(platform_rv)
                try:
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    platform_rv = session.scalar(
                        select(PlatformRegistryVersion).where(
                            PlatformRegistryVersion.repository_id == platform_repo.id,
                            PlatformRegistryVersion.version == version,
                        )
                    )
                    if platform_rv is None:
                        raise
                else:
                    session.refresh(platform_rv)
            else:
                platform_rv.manifest = manifest
                platform_rv.tarball_uri = fake_tarball_uri
                session.commit()

            # Do not replace an already-selected live platform registry version.
            # Integration tests run against Docker services that sync a real
            # builtin tarball; clobbering it with this fixture's fake tarball can
            # make unrelated workflow executions try to download s3://test/test.tar.gz.
            current_platform_version = (
                session.scalar(
                    select(PlatformRegistryVersion).where(
                        PlatformRegistryVersion.id == platform_repo.current_version_id
                    )
                )
                if platform_repo.current_version_id is not None
                else None
            )
            if _should_select_fixture_platform_current(
                sync_db_uri,
                current_version=current_platform_version.version
                if current_platform_version is not None
                else None,
                fixture_version=version,
            ):
                platform_repo.current_version_id = platform_rv.id
                session.commit()

            # Create PlatformRegistryIndex entries for each action in the manifest
            # This is required for get_actions_from_index to work in agent tools
            from tracecat.db.models import PlatformRegistryIndex

            for _action_name, action_data in manifest_actions.items():
                existing_index = session.scalar(
                    select(PlatformRegistryIndex).where(
                        PlatformRegistryIndex.registry_version_id == platform_rv.id,
                        PlatformRegistryIndex.namespace == action_data["namespace"],
                        PlatformRegistryIndex.name == action_data["name"],
                    )
                )
                if existing_index is None:
                    # Ensure include_in_schema is True so actions appear in list queries
                    options = action_data.get("options", {})
                    options.setdefault("include_in_schema", True)  # ty: ignore[missing-union-attribute, no-matching-overload]
                    index_entry = PlatformRegistryIndex(
                        registry_version_id=platform_rv.id,
                        namespace=action_data["namespace"],
                        name=action_data["name"],
                        action_type=action_data["action_type"],
                        description=action_data.get("description", ""),
                        default_title=action_data.get("default_title"),
                        display_group=action_data.get("display_group"),
                        doc_url=action_data.get("doc_url"),
                        author=action_data.get("author"),
                        deprecated=action_data.get("deprecated"),
                        secrets=action_data.get("secrets"),
                        interface=action_data.get("interface", {}),
                        options=options,
                    )
                    session.add(index_entry)
                    # Commit each entry individually to handle race conditions
                    # with pytest-xdist parallel workers
                    try:
                        session.commit()
                    except IntegrityError:
                        session.rollback()
                        # Entry already exists from another worker, continue

            logger.info(
                "Created platform registry version with manifest and index",
                extra={
                    "db_uri": sync_db_uri,
                    "version": version,
                    "num_actions": len(manifest_actions),
                },
            )

        sync_engine.dispose()

    # Seed both the per-test database and the default engine DB (used by services via with_session()).
    target_uris = {TEST_DB_CONFIG.test_url_sync, config.TRACECAT__DB_URI}
    for uri in sorted(target_uris):
        _seed_registry_version(uri)

    yield
    # No cleanup needed - the database is dropped at the end of the session


def _should_select_fixture_platform_current(
    sync_db_uri: str,
    *,
    current_version: str | None,
    fixture_version: str,
) -> bool:
    """Return whether the fixture platform version should be current.

    The fake fixture tarball is safe as the selected version when no platform
    current exists yet. The shared/default DB may also be used by live executor
    services, so preserve any existing live current selection instead of
    clobbering it with the fixture version.
    """
    if sync_db_uri == TEST_DB_CONFIG.test_url_sync:
        return True
    return current_version is None or current_version == fixture_version


@pytest.fixture(scope="function")
async def session() -> AsyncGenerator[AsyncSession, None]:
    """Creates a new database session joined to an external transaction.

    This fixture creates a nested transaction using SAVEPOINT, allowing
    each test to commit/rollback without affecting other tests.
    """
    async_engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        isolation_level="SERIALIZABLE",
        poolclass=NullPool,  # Prevent connection accumulation in parallel tests
    )

    # Connect and begin the outer transaction
    async with async_engine.connect() as connection:
        await connection.begin()
        # Avoid CI hangs: fail fast on lock waits and runaway statements.
        # NOTE: SET LOCAL scopes these settings to the surrounding transaction.
        await connection.execute(text("SET LOCAL lock_timeout = '30s'"))
        await connection.execute(text("SET LOCAL statement_timeout = '5min'"))

        # Create session bound to this connection
        async_session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

        try:
            yield async_session
        finally:
            invalidate_org_entitlement_cache()
            try:
                await async_session.close()
                # Rollback the outer transaction, invalidating everything done in the test
                await connection.rollback()
            except Exception as e:
                logger.error(f"Error during session cleanup: {e}")
            finally:
                try:
                    await async_engine.dispose()
                except Exception as e:
                    logger.error(f"Error disposing engine: {e}")


@pytest.fixture(autouse=True, scope="session")
def env_sandbox(monkeysession: pytest.MonkeyPatch):
    load_dotenv()
    logger.info("Setting up environment variables")
    importlib.reload(config)
    monkeysession.setattr(config, "TRACECAT__APP_ENV", "development")
    # Keep test baseline behavior for suites that are not exercising entitlement
    # migration logic directly. Explicit entitlement tests can still override this.
    monkeysession.setattr(
        tier_defaults,
        "DEFAULT_ENTITLEMENTS",
        tier_defaults.DEFAULT_ENTITLEMENTS.model_copy(
            update={
                "git_sync": True,
                "agent_addons": True,
                "case_addons": True,
                "multi_workspace": True,
            }
        ),
    )

    # Use module-level IN_DOCKER detection for host selection
    db_host = "postgres_db" if IN_DOCKER else "localhost"
    temporal_host = "temporal" if IN_DOCKER else "localhost"
    api_host = "api" if IN_DOCKER else "localhost"
    blob_storage_host = "minio" if IN_DOCKER else "localhost"

    db_uri = f"postgresql+psycopg://postgres:postgres@{db_host}:{PG_PORT}/postgres"
    monkeysession.setattr(config, "TRACECAT__DB_URI", db_uri)
    monkeysession.setattr(
        config, "TEMPORAL__CLUSTER_URL", f"http://{temporal_host}:{TEMPORAL_PORT}"
    )
    blob_storage_endpoint = f"http://{blob_storage_host}:{MINIO_PORT}"
    monkeysession.setattr(
        config, "TRACECAT__BLOB_STORAGE_ENDPOINT", blob_storage_endpoint
    )
    # Configure MinIO for result externalization (StoredObject -> S3)
    monkeysession.setattr(
        config, "TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW", MINIO_WORKFLOW_BUCKET
    )
    monkeysession.setattr(
        config, "TRACECAT__BLOB_STORAGE_BUCKET_AGENT", MINIO_WORKFLOW_BUCKET
    )
    monkeysession.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True)
    # Externalize all results for testing (threshold=0)
    monkeysession.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES", 0)
    monkeysession.setattr(config, "TRACECAT__AUTH_ALLOWED_DOMAINS", ["tracecat.com"])
    if os.getenv("TRACECAT__CONTEXT_COMPRESSION_ENABLED"):
        logger.info("Enabling compression for workflow context")
        monkeysession.setattr(config, "TRACECAT__CONTEXT_COMPRESSION_ENABLED", True)
        # Force compression for local unit tests
        monkeysession.setattr(config, "TRACECAT__CONTEXT_COMPRESSION_THRESHOLD_KB", 0)

    # Add Homebrew path for macOS development environments
    monkeysession.setattr(
        config,
        "TRACECAT__SYSTEM_PATH",
        "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    )

    monkeysession.setenv("TRACECAT__DB_URI", db_uri)
    monkeysession.setenv("TRACECAT__BLOB_STORAGE_ENDPOINT", blob_storage_endpoint)
    monkeysession.setenv(
        "TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW", MINIO_WORKFLOW_BUCKET
    )
    monkeysession.setenv("TRACECAT__BLOB_STORAGE_BUCKET_AGENT", MINIO_WORKFLOW_BUCKET)
    monkeysession.setenv("TRACECAT__RESULT_EXTERNALIZATION_ENABLED", "true")
    monkeysession.setenv("TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES", "0")
    # monkeysession.setenv("TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode())
    # Point API URL to appropriate host
    api_url = f"http://{api_host}:8000"
    executor_url = f"http://{'executor' if IN_DOCKER else 'localhost'}:8001"
    monkeysession.setattr(config, "TRACECAT__API_URL", api_url)
    monkeysession.setenv("TRACECAT__API_URL", api_url)
    monkeysession.setenv("TRACECAT__EXECUTOR_URL", executor_url)
    monkeysession.setattr(
        config,
        "TRACECAT__ACTION_GATEWAY_SOCKET",
        str(ACTION_GATEWAY_TEST_SOCKET),
    )
    monkeysession.setenv(
        "TRACECAT__ACTION_GATEWAY_SOCKET",
        str(ACTION_GATEWAY_TEST_SOCKET),
    )
    # Use TestBackend for in-process executor (no sandbox overhead) unless overridden.
    # Isolation checks see the direct backend; only worker backend creation changes.
    if not IN_DOCKER:
        monkeysession.setattr(
            config, "TRACECAT__EXECUTOR_BACKEND", ExecutorBackendType.DIRECT
        )
        monkeysession.setenv("TRACECAT__EXECUTOR_BACKEND", ExecutorBackendType.DIRECT)
        monkeysession.setattr(
            executor_backends, "_create_backend", lambda _backend_type: TestBackend()
        )
    monkeysession.setenv("TRACECAT__PUBLIC_API_URL", f"http://{api_host}/api")
    service_key = os.environ["TRACECAT__SERVICE_KEY"]
    monkeysession.setattr(config, "TRACECAT__SERVICE_KEY", service_key)
    monkeysession.setenv("TRACECAT__SERVICE_KEY", service_key)
    monkeysession.setenv("TRACECAT__SIGNING_SECRET", "test-signing-secret")
    monkeysession.setenv("USER_AUTH_SECRET", "test-user-auth-secret")
    monkeysession.setattr(config, "USER_AUTH_SECRET", "test-user-auth-secret")
    monkeysession.setenv("TEMPORAL__CLUSTER_URL", f"http://{temporal_host}:7233")
    monkeysession.setenv("TEMPORAL__CLUSTER_NAMESPACE", "default")
    # Use worker-specific task queues for pytest-xdist isolation
    monkeysession.setenv("TEMPORAL__CLUSTER_QUEUE", TEMPORAL_TASK_QUEUE)
    monkeysession.setattr(config, "TEMPORAL__CLUSTER_QUEUE", TEMPORAL_TASK_QUEUE)
    monkeysession.setenv("TRACECAT__EXECUTOR_QUEUE", EXECUTOR_TASK_QUEUE)
    monkeysession.setattr(config, "TRACECAT__EXECUTOR_QUEUE", EXECUTOR_TASK_QUEUE)
    monkeysession.setenv("TRACECAT__AGENT_QUEUE", AGENT_TASK_QUEUE)
    monkeysession.setattr(config, "TRACECAT__AGENT_QUEUE", AGENT_TASK_QUEUE)

    yield
    logger.info("Environment variables cleaned up")


@pytest.fixture(scope="session")
def inprocess_api_server(
    env_sandbox: None,
    default_org: None,
    workflow_bucket: None,
    redis_server: None,
    monkeysession: pytest.MonkeyPatch,
) -> Iterator[str]:
    """Run the real Tracecat API on localhost without building the Docker image.

    The API runs in a separate local process instead of a thread so SQLAlchemy's
    async engine/pool is never shared across the pytest and Uvicorn event loops.
    """
    port = _get_free_tcp_port()
    api_url = f"http://127.0.0.1:{port}"
    monkeysession.setattr(config, "TRACECAT__API_URL", api_url)
    monkeysession.setenv("TRACECAT__API_URL", api_url)
    monkeysession.setattr(config, "TRACECAT__PUBLIC_API_URL", f"{api_url}/api")
    monkeysession.setenv("TRACECAT__PUBLIC_API_URL", f"{api_url}/api")

    api_env = os.environ.copy()
    api_env["TRACECAT__API_URL"] = api_url
    api_env["TRACECAT__PUBLIC_API_URL"] = f"{api_url}/api"

    log_file = tempfile.NamedTemporaryFile(
        mode="w+",
        prefix=f"tracecat-api-{WORKER_ID}-",
        suffix=".log",
        delete=True,
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "tracecat.api.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
            "--no-access-log",
        ],
        env=api_env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for_http_ok(f"{api_url}/health")
        yield api_url
    except Exception as exc:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log_file.seek(0)
        logs = log_file.read()[-4000:]
        raise RuntimeError(f"Tracecat API test server failed. Logs:\n{logs}") from exc
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        log_file.close()


# Each LLM entry point's binding of the budget hold.
_LLM_BUDGET_HOLDS = (
    ("tracecat.agent.gateway", "_hold_call_budget"),
    ("tracecat.agent.sandbox.llm_proxy", "hold_llm_call"),
    ("tracecat.agent.llm", "hold_llm_call"),
)


@pytest.fixture(autouse=True)
def llm_budget_holds_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """LLM entry points admit every call without a budget check.

    Budget suites override this fixture to run the real holds on Postgres.
    Only modules a test already imported are patched, so none is imported here.
    """

    async def no_hold(*args: object, **kwargs: object) -> None:
        del args, kwargs

    for module_name, attribute in _LLM_BUDGET_HOLDS:
        if (module := sys.modules.get(module_name)) is not None:
            monkeypatch.setattr(module, attribute, no_hold)


@pytest.fixture(autouse=True)
def api_server_for_requires_api_tests(
    request: pytest.FixtureRequest,
    monkeysession: pytest.MonkeyPatch,
) -> None:
    """Select the API harness for tests marked ``requires_api``.

    PR CI uses an in-process uvicorn server to keep behavioral coverage without
    building the API image. Full integration jobs keep using the external API.
    """
    if request.node.get_closest_marker("requires_api") is None:
        return

    mode = os.environ.get("TRACECAT_TEST_API_MODE", "external")
    if mode == "inprocess":
        request.getfixturevalue("inprocess_api_server")
    elif mode == "external":
        if api_url := os.environ.get("TRACECAT_TEST_EXTERNAL_API_URL"):
            monkeysession.setattr(config, "TRACECAT__API_URL", api_url)
            monkeysession.setenv("TRACECAT__API_URL", api_url)
        return
    else:
        pytest.fail(
            "TRACECAT_TEST_API_MODE must be either 'inprocess' or 'external', "
            f"got {mode!r}"
        )


@pytest.fixture(scope="session")
def mock_user_id() -> uuid.UUID:
    # Predictable uuid4 for testing
    return uuid.UUID("44444444-aaaa-4444-aaaa-444444444444")


@pytest.fixture(scope="session")
def mock_org_id() -> uuid.UUID:
    # Worker-specific org ID for pytest-xdist isolation
    # Each worker gets a unique org ID to avoid conflicts in shared resources (e.g., MinIO)
    # Format: 00000000-0000-4444-aaaa-00000000000N where N is worker number
    return uuid.UUID(f"00000000-0000-4444-aaaa-{WORKER_OFFSET:012d}")


@pytest.fixture(scope="function")
async def test_role(test_workspace, mock_org_id):
    """Create a test role for the test session and set `ctx_role`."""
    service_role = Role(
        type="service",
        user_id=mock_org_id,
        organization_id=mock_org_id,
        workspace_id=test_workspace.id,
        service_id="tracecat-runner",
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-runner"],
    )
    token = ctx_role.set(service_role)
    try:
        yield service_role
    finally:
        ctx_role.reset(token)


@pytest.fixture(scope="function")
async def test_admin_role(test_workspace, mock_org_id):
    """Create a test role for the test session and set `ctx_role`."""
    admin_role = Role(
        type="user",
        user_id=mock_org_id,
        organization_id=mock_org_id,
        workspace_id=test_workspace.id,
        service_id="tracecat-runner",
        scopes=ADMIN_SCOPES | ORG_ADMIN_SCOPES,
    )
    token = ctx_role.set(admin_role)
    try:
        yield admin_role
    finally:
        ctx_role.reset(token)


@pytest.fixture(scope="function")
async def test_organization(mock_org_id):
    """Create or get a test organization for the test session."""
    async with get_async_session_context_manager() as session:
        # Check if organization exists
        result = await session.execute(
            select(Organization).where(Organization.id == mock_org_id)
        )
        org = result.scalar_one_or_none()
        if org is None:
            # Create test organization
            # Use WORKER_OFFSET in slug to avoid collisions in parallel xdist workers
            org = Organization(
                id=mock_org_id,
                name="Test Organization",
                slug=f"test-org-{WORKER_OFFSET}",
                is_active=True,
            )
            session.add(org)
            try:
                await session.commit()
                await session.refresh(org)
                logger.debug("Created test organization", organization=org)
            except IntegrityError:
                # Race condition: another test created the org first
                await session.rollback()
                result = await session.execute(
                    select(Organization).where(Organization.id == mock_org_id)
                )
                org = result.scalar_one_or_none()
                if org is None:
                    raise
                logger.debug(
                    "Got existing test organization after race", organization=org
                )
        yield org


@pytest.fixture(scope="function")
async def session_test_organization(session, mock_org_id):
    """Create a test organization in the test's session.

    Use this fixture when the test needs an organization that's visible
    within the test's isolated database session (e.g., for FK constraints).
    """
    # Check if organization exists in this session
    result = await session.execute(
        select(Organization).where(Organization.id == mock_org_id)
    )
    org = result.scalar_one_or_none()
    if org is None:
        # Create test organization in the test's session
        # Use WORKER_OFFSET in slug to avoid collisions in parallel xdist workers
        org = Organization(
            id=mock_org_id,
            name="Test Organization",
            slug=f"test-org-{WORKER_OFFSET}",
            is_active=True,
        )
        session.add(org)
        await session.flush()  # Make visible in session without committing
        logger.debug("Created test organization in session", organization=org)
    return org


@pytest.fixture(scope="function")
async def test_workspace(test_organization, mock_org_id):
    """Create a test workspace for the test session."""
    ws_id = uuid.uuid4()
    workspace_name = f"__test_workspace_{ws_id.hex[:8]}"

    # Use a role with organization_id and org_role for the WorkspaceService
    org_role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=mock_org_id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-service"],
    )

    async with WorkspaceService.with_session(role=org_role) as svc:
        workspace = await svc.create_workspace(name=workspace_name, override_id=ws_id)

    logger.debug("Created test workspace", workspace=workspace)
    try:
        yield workspace
    finally:
        logger.debug("Teardown test workspace")
        try:
            async with WorkspaceService.with_session(role=org_role) as svc:
                await svc.delete_workspace(ws_id)
        except Exception as e:
            logger.warning(f"Error during workspace cleanup: {e}")


@pytest.fixture(scope="session")
def temporal_client():
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        policy = asyncio.get_event_loop_policy()
        loop = policy.new_event_loop()

    client = loop.run_until_complete(get_temporal_client())
    return client


@pytest.fixture(scope="function")
async def db_session_with_repo(test_role):
    """Fixture that creates a db session and temporary repository."""

    async with RegistryReposService.with_session(role=test_role) as svc:
        db_repo = await svc.create_repository(
            RegistryRepositoryCreate(
                origin=f"git+ssh://git@github.com/TracecatHQ/dummy-repo-{uuid.uuid4().hex[:8]}.git"
            )
        )
        try:
            yield svc.session, db_repo.id
        finally:
            try:
                await svc.delete_repository(db_repo)
                logger.info("Cleaned up db repo")
            except Exception as e:
                logger.error("Error cleaning up repo", e=e)


_svc_org_committed = False


@pytest.fixture
async def svc_organization(session: AsyncSession) -> AsyncGenerator[Organization, None]:
    """Service test fixture. Create an organization for service tests."""
    # Check if organization exists
    result = await session.execute(
        select(Organization).where(Organization.id == TEST_ORG_ID)
    )
    org = result.scalar_one_or_none()
    if org is None:
        org = Organization(
            id=TEST_ORG_ID,
            name="Test Organization",
            slug=f"test-org-{TEST_ORG_ID.hex[:8]}",
            is_active=True,
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)

    # Also ensure the organization exists in the default engine. It is committed
    # and never deleted, so one check per xdist worker is enough.
    global _svc_org_committed
    if not _svc_org_committed:
        async with get_async_session_context_manager() as global_session:
            await global_session.execute(text("SET LOCAL lock_timeout = '5s'"))
            await global_session.execute(text("SET LOCAL statement_timeout = '30s'"))
            result = await global_session.execute(
                select(Organization).where(Organization.id == TEST_ORG_ID)
            )
            existing = result.scalar_one_or_none()
            if existing is None:
                global_session.add(
                    Organization(
                        id=TEST_ORG_ID,
                        name="Test Organization",
                        slug=f"test-org-{TEST_ORG_ID.hex[:8]}",
                        is_active=True,
                    )
                )
                await global_session.commit()
        _svc_org_committed = True

    yield org


@pytest.fixture
async def svc_workspace(
    session: AsyncSession, svc_organization: Organization
) -> AsyncGenerator[Workspace, None]:
    """Service test fixture. Create a function scoped test workspace."""
    workspace = Workspace(
        name="test-workspace",
        organization_id=svc_organization.id,
    )
    session.add(workspace)
    await session.commit()

    # Also persist the workspace in the default engine used by BaseWorkspaceService
    # so services that use `with_session()` (and thus `get_async_session_context_manager`)
    # can see the same workspace and satisfy foreign key constraints.
    async with get_async_session_context_manager() as global_session:
        # Set timeouts to avoid deadlocks with parallel workers
        await global_session.execute(text("SET LOCAL lock_timeout = '5s'"))
        await global_session.execute(text("SET LOCAL statement_timeout = '30s'"))
        # Avoid duplicate insert if the workspace already exists
        result = await global_session.execute(
            select(Workspace).where(Workspace.id == workspace.id)
        )
        existing = result.scalar_one_or_none()
        if existing is None:
            global_session.add(
                Workspace(
                    id=workspace.id,
                    name=workspace.name,
                    organization_id=workspace.organization_id,
                )
            )
            await global_session.commit()

    try:
        yield workspace
    finally:
        logger.debug("Cleaning up test workspace")
        # Clean up workspace from global session (postgres database) first
        try:
            async with get_async_session_context_manager() as global_cleanup_session:
                # Set timeouts to avoid deadlocks with parallel workers
                await global_cleanup_session.execute(
                    text("SET LOCAL lock_timeout = '5s'")
                )
                await global_cleanup_session.execute(
                    text("SET LOCAL statement_timeout = '30s'")
                )
                # Core DELETE lets FK ON DELETE CASCADE do the work in one
                # statement instead of the ORM loading every child collection.
                await global_cleanup_session.execute(
                    delete(Workspace).where(Workspace.id == workspace.id)
                )
                await global_cleanup_session.commit()
        except Exception as e:
            logger.error(f"Error cleaning up workspace from global session: {e}")
        # The test-session copy is discarded when the `session` fixture rolls
        # back its outer transaction, so no explicit delete is needed here.


@pytest.fixture
async def svc_role(svc_workspace: Workspace) -> Role:
    """Service test fixture. Create a function scoped test role."""
    return Role(
        type="user",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


@pytest.fixture
async def svc_admin_role(svc_workspace: Workspace) -> Role:
    """Service test fixture. Create a function scoped test role."""
    return Role(
        type="user",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ORG_ADMIN_SCOPES,
    )


# MinIO and S3 testing fixtures
@pytest.fixture(scope="session")
def minio_server():
    """Verify MinIO is available via docker-compose.

    MinIO should be started externally via:
    - CI: docker-compose in workflow
    - Local: `just dev` or `docker-compose up`
    """
    endpoint = f"localhost:{MINIO_PORT}"
    for _ in range(30):
        try:
            access_key, secret_key = _minio_credentials()
            client = Minio(
                endpoint,
                access_key=access_key,
                secret_key=secret_key,
                secure=False,
            )
            list(client.list_buckets())
            logger.info(f"MinIO available on port {MINIO_PORT}")
            yield
            return
        except Exception:
            time.sleep(1)

    pytest.fail(
        f"MinIO not available on port {MINIO_PORT}. "
        "Start it with: docker-compose -f docker-compose.dev.yml up -d minio"
    )


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket(minio_server, env_sandbox):
    """Create test storage buckets and reset object storage.

    This fixture:
    1. Creates the bucket used by S3ObjectStorage for StoredObject externalization
    2. Creates API-owned buckets that are needed when tests run without API startup
    3. Reloads the blob module to pick up the test config
    4. Resets the object storage singleton so it uses S3ObjectStorage

    Session-scoped and autouse to ensure all tests use S3-backed object storage.
    Depends on env_sandbox to ensure config is set before we create the bucket.
    """
    from tracecat.storage import blob
    from tracecat.storage import object as object_module

    # Reload blob module to pick up MinIO config
    importlib.reload(blob)

    access_key, secret_key = _minio_credentials()
    client = Minio(
        f"localhost:{MINIO_PORT}",
        access_key=access_key,
        secret_key=secret_key,
        secure=False,
    )
    bucket_names = {
        config.TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS,
        config.TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY,
        config.TRACECAT__BLOB_STORAGE_BUCKET_SKILLS,
        config.TRACECAT__BLOB_STORAGE_BUCKET_AGENT,
        config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW,
    }
    for bucket_name in sorted(bucket_names):
        try:
            if not client.bucket_exists(bucket_name):
                client.make_bucket(bucket_name)
                logger.info(f"Created MinIO bucket: {bucket_name}")
        except S3Error as e:
            if e.code != "BucketAlreadyOwnedByYou":
                raise

    # Reset object storage singleton so it picks up the test config (S3ObjectStorage)
    object_module.reset_object_storage()
    logger.info("Reset object storage for S3-backed externalization")

    yield

    # Cleanup: reset object storage after tests
    object_module.reset_object_storage()


@pytest.fixture
async def minio_client(minio_server) -> AsyncGenerator[Minio, None]:
    """Create MinIO client for testing."""
    access_key, secret_key = _minio_credentials()
    client = Minio(
        f"localhost:{MINIO_PORT}",
        access_key=access_key,
        secret_key=secret_key,
        secure=False,
    )
    yield client


@pytest.fixture
async def minio_bucket(minio_client: Minio) -> AsyncGenerator[str, None]:
    """Create and cleanup a test bucket in MinIO."""
    bucket_name = f"test-bucket-{uuid.uuid4().hex[:8]}"

    # Create test bucket
    try:
        if not minio_client.bucket_exists(bucket_name):
            minio_client.make_bucket(bucket_name)
    except S3Error as e:
        if e.code != "BucketAlreadyOwnedByYou":
            raise

    yield bucket_name

    # Cleanup: remove all objects and bucket
    try:
        objects = minio_client.list_objects(bucket_name, recursive=True)
        for obj in objects:
            if obj.object_name:  # Check for None
                minio_client.remove_object(bucket_name, obj.object_name)
        minio_client.remove_bucket(bucket_name)
    except S3Error:
        pass  # Ignore cleanup errors


@pytest.fixture
def mock_s3_secrets():
    """Mock S3 secrets to use MinIO credentials."""
    access_key, secret_key = _minio_credentials()
    secrets_manager.set("AWS_ACCESS_KEY_ID", access_key)
    secrets_manager.set("AWS_SECRET_ACCESS_KEY", secret_key)
    secrets_manager.set("AWS_REGION", "us-east-1")


@pytest.fixture
async def aioboto3_minio_client(monkeypatch):
    """Fixture that mocks aioboto3 to use MinIO endpoint."""

    # Mock get_session to return session with MinIO credentials
    async def mock_get_session():
        access_key, secret_key = _minio_credentials()
        return aioboto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="us-east-1",
        )

    # Mock client creation to use MinIO endpoint
    original_client = aioboto3.Session.client

    def mock_client(self, service_name, **kwargs):
        if service_name == "s3":
            kwargs["endpoint_url"] = f"http://localhost:{MINIO_PORT}"
        return original_client(self, service_name, **kwargs)

    # Apply mocks using monkeypatch
    monkeypatch.setattr(boto3_module, "get_session", mock_get_session)
    monkeypatch.setattr(aioboto3.Session, "client", mock_client)

    yield


@pytest.fixture(scope="function")
def threadpool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(max_workers=4) as executor:
        yield executor


@pytest.fixture(scope="function")
async def executor_backend() -> AsyncGenerator[ExecutorBackend, None]:
    """Initialize the executor backend and its worker-owned action gateway."""
    from tracecat.executor.action_gateway.server import ActionGateway
    from tracecat.executor.backends import (
        initialize_executor_backend,
        shutdown_executor_backend,
    )

    action_gateway = ActionGateway(socket_path=ACTION_GATEWAY_TEST_SOCKET)
    await action_gateway.start()
    try:
        backend = await initialize_executor_backend()
        yield backend
    finally:
        await shutdown_executor_backend()
        await action_gateway.stop()


@pytest.fixture(scope="function")
async def test_worker_factory(
    threadpool: ThreadPoolExecutor,
) -> AsyncGenerator[Callable[..., Worker], Any]:
    """Factory fixture to create workers with proper ThreadPoolExecutor cleanup."""

    def create_worker(
        client: Client,
        *,
        activities: list[Callable] | None = None,
        task_queue: str | None = None,
        workflows: list[type] | None = None,
    ) -> Worker:
        """Create a worker with the same configuration as production."""

        activities = get_activities() if activities is None else activities
        # DSL workers always need the dependency compilation bootstrap activity.
        compile_activity = DSLActivities.compile_dsl_dependencies_activity
        if compile_activity not in activities:
            activities = [*activities, compile_activity]
        return Worker(
            client=client,
            task_queue=task_queue or os.environ["TEMPORAL__CLUSTER_QUEUE"],
            activities=activities,
            workflows=workflows or [DSLWorkflow],
            workflow_runner=new_sandbox_runner(),
            interceptors=[RuntimeErrorAttributionInterceptor()],
            activity_executor=threadpool,
        )

    yield create_worker


@pytest.fixture(scope="function")
async def test_executor_worker_factory(
    threadpool: ThreadPoolExecutor,
    executor_backend: ExecutorBackend,
) -> AsyncGenerator[Callable[..., Worker], Any]:
    """Factory fixture to create executor workers with TestBackend.

    This worker listens on the shared-action-queue and handles execute_action_activity.
    Uses TestBackend for in-process execution without sandbox overhead.
    """
    from tracecat.executor.activities import ExecutorActivities

    def create_worker(
        client: Client,
        *,
        task_queue: str | None = None,
    ) -> Worker:
        """Create an executor worker for testing."""
        return Worker(
            client=client,
            task_queue=task_queue or config.TRACECAT__EXECUTOR_QUEUE,
            activities=ExecutorActivities.get_activities(),
            activity_executor=threadpool,
        )

    yield create_worker


# ---------------------------------------------------------------------------
# 3rd party credentials
# Loaded in either via dotenv or env vars into the mocked Tracecat secrets manager
# ---------------------------------------------------------------------------

### OpenAI


@pytest.fixture
def mock_openai_secrets(monkeypatch: pytest.MonkeyPatch):
    """Set up env_sandbox with OpenAI API key from environment."""

    openai_key = os.getenv("OPENAI_API_KEY")
    if not openai_key:
        pytest.skip("OPENAI_API_KEY not found in environment")

    with (
        patch("tracecat_registry._internal.secrets.get") as mock_get,
        secrets_manager.env_sandbox({"OPENAI_API_KEY": openai_key}),
    ):

        def side_effect(key: str):
            if key == "OPENAI_API_KEY":
                return openai_key
            return None

        mock_get.side_effect = side_effect
        yield mock_get


### Anthropic


@pytest.fixture
def mock_anthropic_secrets():
    """Set up env_sandbox with Anthropic API key from environment."""
    anthropic_key = os.getenv("ANTHROPIC_API_KEY")
    if not anthropic_key:
        pytest.skip("ANTHROPIC_API_KEY not found in environment")

    with (
        patch("tracecat_registry._internal.secrets.get") as mock_get,
        secrets_manager.env_sandbox({"ANTHROPIC_API_KEY": anthropic_key}),
    ):

        def side_effect(key: str):
            if key == "ANTHROPIC_API_KEY":
                return anthropic_key
            return None

        mock_get.side_effect = side_effect
        yield mock_get


### Bedrock


@pytest.fixture
def mock_bedrock_secrets():
    """Set up env_sandbox with AWS credentials from environment for Bedrock."""
    aws_access_key = os.getenv("AWS_ACCESS_KEY_ID")
    aws_secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
    aws_region = os.getenv("AWS_REGION", "us-east-1")

    if not aws_access_key or not aws_secret_key:
        pytest.skip(
            "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY not found in environment"
        )

    with (
        patch("tracecat_registry._internal.secrets.get") as mock_get,
        secrets_manager.env_sandbox(
            {
                "AWS_ACCESS_KEY_ID": aws_access_key,
                "AWS_SECRET_ACCESS_KEY": aws_secret_key,
                "AWS_REGION": aws_region,
            }
        ),
    ):

        def side_effect(key: str):
            if key == "AWS_ACCESS_KEY_ID":
                return aws_access_key
            if key == "AWS_SECRET_ACCESS_KEY":
                return aws_secret_key
            if key == "AWS_REGION":
                return aws_region
            return None

        mock_get.side_effect = side_effect
        yield mock_get


### Slack


@pytest.fixture
def mock_slack_secrets():
    """Mock Slack secrets lookups for direct SDK access while keeping env sandbox."""
    slack_token = os.getenv("SLACK_BOT_TOKEN")
    if not slack_token:
        pytest.skip("SLACK_BOT_TOKEN not found in environment")

    with (
        patch("tracecat_registry._internal.secrets.get") as mock_get,
        secrets_manager.env_sandbox({"SLACK_BOT_TOKEN": slack_token}),
    ):

        def side_effect(key: str):
            if key == "SLACK_BOT_TOKEN":
                return slack_token
            return None

        mock_get.side_effect = side_effect
        yield mock_get


# ---------------------------------------------------------------------------
# Agent fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def mock_agent_session(session: AsyncSession, svc_role: Role):
    """Create a mock AgentSession directly in the database.

    This is a lightweight fixture for tests that need a valid session_id
    to satisfy foreign key constraints (e.g., approval tests).
    """
    from tracecat.db.models import AgentSession

    session_id = uuid.uuid4()
    agent_session = AgentSession(
        id=session_id,
        title="Mock Test Session",
        workspace_id=svc_role.workspace_id,
        entity_type="workflow",
        entity_id=uuid.uuid4(),
    )
    session.add(agent_session)
    await session.commit()
    await session.refresh(agent_session)
    return agent_session


@pytest.fixture
def provider_credentials(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Resolve every run's provider credentials to what the returned mock gives.

    The mock gets ``(provider, **kwargs)`` and returns the values, or a whole
    ``ResolvedProviderCredentials``. Tests of resolution itself seed Postgres.
    """
    values = AsyncMock(return_value={"OPENAI_API_KEY": "synthetic"})

    async def resolve(
        _session: object, *, role: Role, provider: str | None, **kwargs: Any
    ) -> ResolvedProviderCredentials:
        del role
        kwargs.pop("checks", None)
        resolved = await values(provider, **kwargs)
        if isinstance(resolved, ResolvedProviderCredentials):
            return resolved
        return ResolvedProviderCredentials(
            source=ProviderCredentialSource.ORG_DEFAULT,
            provider=provider or "",
            values=resolved,
            catalog_id=kwargs.get("catalog_id"),
        )

    monkeypatch.setattr(
        "tracecat.agent.provider_key.resolution.resolve_provider_credentials", resolve
    )
    return values
