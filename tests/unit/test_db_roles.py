"""Tests for the Postgres role bootstrap (``python -m tracecat.db.roles``).

Invariants:
- Bootstrap run by a non-superuser CREATEROLE admin (the RDS master's shape)
  creates the keyrings and login roles and is safe to rerun.
- Migrations run to head as ``migrator`` leave every ``public`` object owned
  by the owner keyring and none by ``migrator``.
- ``app`` is not a superuser, has no BYPASSRLS and owns nothing in
  ``public``, yet has DML there and can create, own (through the dynamic
  owner keyring) and alter a dynamic table with an FK to ``case``.
- The enforce-mode login check accepts ``app`` and refuses a superuser and
  ``migrator``.
- ``--sql`` output contains no passwords and applies the same topology.
- ``migrate`` never logs in as the admin: it runs alembic as the configured
  login, stops (before migrating) while the role setup stamp is behind, the
  login isn't ``migrator`` or ``public`` awaits the upgrade, and then applies
  the owner-level grants as ``migrator``, which needs no CREATEROLE.
- Admin-level SQL can't change without a ``ROLE_SETUP_VERSION`` bump.
- A login role's members are judged by each grant's own flags: on PG 16+ the
  running admin's ADMIN-only creator grant passes, even where pg_has_role
  reports USAGE or SET for it (Azure), and an INHERIT or SET grant fails.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import cast

import psycopg
import pytest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, create_engine, make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.service import CaseFieldsService
from tracecat.db import roles as roles_module
from tracecat.db.engine import verify_rls_enforceable_login
from tracecat.db.models import Base, Organization, Workspace
from tracecat.db.rls import set_rls_context, set_rls_context_from_role
from tracecat.db.roles import (
    READONLY_HIDDEN_COLUMNS,
    ROLE_SETUP_VERSION,
    LoginMethod,
    LoginPasswords,
    RoleNames,
    RoleSetupState,
    UnsafeDatabaseLoginError,
    UpgradeResult,
    _admin_conninfo,
    _check_targets,
    _printable,
    admin_statements,
    apply_owner_grants,
    assert_login_can_enforce_rls,
    bootstrap_statements,
    main,
    migrate,
    quote_ident,
    quote_literal,
    read_role_setup,
    render_sql,
    run_bootstrap,
    run_upgrade,
    status,
)
from tracecat.tables.schemas import TableCreate
from tracecat.tables.service import TablesService

REPO_ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "Pa%ss'word"  # % and ' check quoting end to end


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these tests."""
    yield


def _url(user: str, password: str, database: str, driver: str = "") -> str:
    base = make_url(TEST_DB_CONFIG.sys_url_sync)
    url = base.set(
        drivername=f"postgresql{driver}",
        username=user,
        password=password,
        database=database,
    )
    return url.render_as_string(hide_password=False)


def _suffix() -> str:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master").replace("-", "_")
    return f"{worker}_{uuid.uuid4().hex[:8]}"


def _test_roles(suffix: str) -> RoleNames:
    return RoleNames(
        owner=f"owner_{suffix}",
        dynamic_owner=f"dyn_owner_{suffix}",
        readonly=f"readonly_{suffix}",
        # Hyphens, as in Entra principal names, need quoting everywhere.
        migrator=f"migrator-{suffix}",
        app=f"app-{suffix}",
        agent_runtime=f"runtime-{suffix}",
    )


@dataclass(frozen=True, slots=True)
class Topology:
    database: str
    admin: str
    roles: RoleNames

    def url(self, user: str, driver: str = "") -> str:
        password = "admin" if user == self.admin else PASSWORD
        return _url(user, password, self.database, driver)


def _run(conn: psycopg.Connection, statement: str) -> psycopg.Cursor:
    """Execute SQL built from quoted test identifiers (psycopg wants LiteralString)."""
    return conn.execute(statement.encode())


def _superuser() -> psycopg.Connection:
    return psycopg.connect(_url("postgres", "postgres", "postgres"), autocommit=True)


def _drop_all(database: str, roles: list[str]) -> None:
    with _superuser() as conn:
        _run(conn, f"DROP DATABASE IF EXISTS {quote_ident(database)} WITH (FORCE)")
        for role in roles:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(role)}")


@pytest.fixture(scope="module")
def topology() -> Iterator[Topology]:
    """Bootstrap as an RDS-shaped admin, migrate as migrator, bootstrap again."""
    suffix = _suffix()
    topo = Topology(f"roles_{suffix}", f"admin_{suffix}", _test_roles(suffix))
    roles = topo.roles
    all_roles = [*roles.logins, *roles.keyrings, topo.admin]
    with _superuser() as conn:
        _run(
            conn,
            f"CREATE ROLE {quote_ident(topo.admin)} LOGIN CREATEROLE PASSWORD 'admin'",
        )
        _run(
            conn,
            f"CREATE DATABASE {quote_ident(topo.database)} OWNER {quote_ident(topo.admin)}",
        )
    passwords = LoginPasswords(PASSWORD, PASSWORD, PASSWORD)
    try:
        # Extensions need a superuser here (rds_superuser on RDS), as an admin would.
        with psycopg.connect(
            _url("postgres", "postgres", topo.database), autocommit=True
        ) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        with psycopg.connect(topo.url(topo.admin), autocommit=True) as conn:
            notes = run_bootstrap(conn, LoginMethod.PASSWORD, passwords, roles)
        assert notes == [f"{name}: password set" for name in roles.logins]

        env = os.environ.copy()
        env["TRACECAT__DB_URI"] = topo.url(roles.migrator, "+psycopg")
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr[-4000:]

        # Rerun: idempotent, and now grants on the migrated objects too.
        with psycopg.connect(topo.url(topo.admin), autocommit=True) as conn:
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        yield topo
    finally:
        _drop_all(topo.database, all_roles)


def test_keyrings_cannot_log_in_and_no_role_bypasses_rls(topology: Topology) -> None:
    roles = topology.roles
    with psycopg.connect(topology.url(topology.admin)) as conn:
        rows = conn.execute(
            "SELECT rolname, rolcanlogin, rolsuper, rolbypassrls FROM pg_roles "
            "WHERE rolname = ANY(%s)",
            ([*roles.keyrings, *roles.logins],),
        ).fetchall()
    by_name = {name: (login, sup, bypass) for name, login, sup, bypass in rows}
    for keyring in roles.keyrings:
        assert by_name[keyring] == (False, False, False)
    for login in roles.logins:
        assert by_name[login] == (True, False, False)


def test_migrations_as_migrator_leave_public_owned_by_owner_keyring(
    topology: Topology,
) -> None:
    roles = topology.roles
    with psycopg.connect(topology.url(roles.migrator)) as conn:
        assert conn.execute("SELECT current_user").fetchone() == (roles.owner,)
        owners = dict(
            conn.execute(
                """
                SELECT pg_get_userbyid(c.relowner), count(*)
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_depend d ON d.objid = c.oid AND d.deptype = 'e'
                WHERE n.nspname = 'public' AND d.objid IS NULL
                GROUP BY 1
                """
            ).fetchall()
        )
    assert set(owners) == {roles.owner}
    assert owners[roles.owner] > 100


def test_app_has_dml_but_no_ownership_in_public(topology: Topology) -> None:
    roles = topology.roles
    with psycopg.connect(topology.url(roles.app)) as conn:
        missing = conn.execute(
            """
            SELECT c.relname FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
              AND NOT has_table_privilege(c.oid, 'SELECT, INSERT, UPDATE, DELETE')
            """
        ).fetchall()
        assert missing == []
        assert conn.execute(
            "SELECT has_schema_privilege('public', 'CREATE')"
        ).fetchone() == (False,)
        assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE TABLE public.not_allowed (id int)")


@pytest.mark.parametrize(
    "function",
    ["maintain_table_row_change_partitions", "maintain_agent_usage_event_partitions"],
)
def test_only_app_may_run_partition_maintenance(
    topology: Topology, function: str
) -> None:
    roles = topology.roles
    signature = f"public.{function}(integer, integer)"
    with psycopg.connect(topology.url(topology.admin)) as conn:
        row = conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE'), "
            "has_function_privilege(%s, %s, 'EXECUTE')",
            (roles.app, signature, roles.readonly, signature),
        ).fetchone()
    assert row == (True, False)
    # Runs as the owner keyring, which the app login is not.
    with psycopg.connect(topology.url(roles.app)) as conn:
        _run(conn, f"SELECT public.{function}(3, 400)")


def test_app_queues_usage_rows_it_can_neither_read_nor_change(
    topology: Topology,
) -> None:
    """The ledger trigger queues the app's rows under enforced RLS, across partition moves."""
    roles = topology.roles
    org_id = uuid.uuid4()
    insert_call = (
        "INSERT INTO agent_usage_event (organization_id, workspace_id, session_id,"
        " model_provider, model_name, service_id, input_tokens, output_tokens,"
        " cache_read_tokens, cache_write_tokens, created_at)"
        " VALUES (%s, %s, %s, 'openai', 'm', 'tracecat-llm-gateway', 1, 1, 0, 0, %s)"
        " RETURNING seq, created_at, tableoid::regclass::text"
    )
    with psycopg.connect(
        _url("postgres", "postgres", topology.database), autocommit=True
    ) as superuser:
        superuser.execute(
            "INSERT INTO organization (id, name, slug, is_active) VALUES (%s, 'o', %s, true)",
            (org_id, f"o-{org_id.hex[:8]}"),
        )
        far_month = superuser.execute(
            "SELECT date_trunc('month', now()) + interval '20 months'"
        ).fetchone()
        assert far_month is not None

        with psycopg.connect(topology.url(roles.app)) as app:
            app.execute(
                "SELECT set_config('app.current_org_id', %s, false)", (str(org_id),)
            )
            current = app.execute(
                insert_call, (org_id, uuid.uuid4(), uuid.uuid4(), "now()")
            ).fetchone()
            # A month with no partition yet lands in the default partition.
            parked = app.execute(
                insert_call, (org_id, uuid.uuid4(), uuid.uuid4(), far_month[0])
            ).fetchone()
            app.commit()
            assert current is not None and parked is not None
            assert parked[2] == "agent_usage_event_default"

            # Tenants can't see, delete, or forge queue rows.
            assert app.execute(
                "SELECT count(*) FROM agent_usage_pending"
            ).fetchone() == (0,)
            assert app.execute("DELETE FROM agent_usage_pending").rowcount == 0
            app.commit()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(
                    "INSERT INTO agent_usage_pending (seq, created_at) VALUES (-1, now())"
                )
            app.rollback()

            # Moving the parked row into its new partition queues nothing twice.
            app.execute("SELECT public.maintain_agent_usage_event_partitions(24, 400)")
            app.commit()
            app.execute(
                "SELECT set_config('app.current_org_id', %s, false)", (str(org_id),)
            )
            moved = app.execute(
                "SELECT tableoid::regclass::text FROM agent_usage_event"
                " WHERE seq = %s AND created_at = %s",
                (parked[0], parked[1]),
            ).fetchone()
            assert moved is not None and moved[0] != "agent_usage_event_default"
            # The new partition got the parent's trigger.
            later = app.execute(
                insert_call, (org_id, uuid.uuid4(), uuid.uuid4(), far_month[0])
            ).fetchone()
            app.commit()
            assert later is not None and later[2] == moved[0]

        queued = superuser.execute(
            "SELECT p.seq, p.created_at FROM agent_usage_pending p"
            " JOIN agent_usage_event e ON e.seq = p.seq AND e.created_at = p.created_at"
            " WHERE e.organization_id = %s ORDER BY p.seq",
            (org_id,),
        ).fetchall()
        assert queued == [
            (current[0], current[1]),
            (parked[0], parked[1]),
            (later[0], later[1]),
        ]
        superuser.execute("DELETE FROM organization WHERE id = %s", (org_id,))


_RESERVE_AS_TENANT = (
    "SELECT public.reserve_agent_budget(%(org)s, %(ws)s, %(call)s, %(call)s, NULL,"
    " NULL, %(call)s, now(), 1, 10, 60)"
    " FROM (SELECT set_config('app.current_org_id', %(tenant_org)s, true),"
    " set_config('app.current_workspace_id', %(tenant_ws)s, true),"
    " set_config('app.rls_bypass', 'off', true)) AS tenant"
)


def test_app_reserves_budget_only_inside_its_own_organization(
    topology: Topology,
) -> None:
    """Under enforced RLS a call can neither reserve for nor release another org."""
    orgs = {name: (uuid.uuid4(), uuid.uuid4()) for name in ("a", "b")}
    with psycopg.connect(
        _url("postgres", "postgres", topology.database), autocommit=True
    ) as superuser:
        for org_id, ws_id in orgs.values():
            superuser.execute(
                "INSERT INTO organization (id, name, slug, is_active)"
                " VALUES (%s, 'o', %s, true)",
                (org_id, f"o-{org_id.hex[:8]}"),
            )
            superuser.execute(
                "INSERT INTO workspace (id, name, organization_id) VALUES (%s, 'w', %s)",
                (ws_id, org_id),
            )
            superuser.execute(
                "INSERT INTO agent_budget (id, organization_id, scope_type, scope_id,"
                " period, cap_usd) VALUES (%s, %s, 'organization', %s, 'monthly', 100)",
                (uuid.uuid4(), org_id, org_id),
            )

        def reserve(
            app: psycopg.Connection, tenant: str, org: str, ws: str, call: uuid.UUID
        ) -> object:
            row = app.execute(
                _RESERVE_AS_TENANT,
                {
                    "org": orgs[org][0],
                    "ws": orgs[ws][1],
                    "call": call,
                    "tenant_org": str(orgs[tenant][0]),
                    "tenant_ws": str(orgs[tenant][1]),
                },
            ).fetchone()
            return row[0] if row else None

        b_call = uuid.uuid4()
        with psycopg.connect(topology.url(topology.roles.app), autocommit=True) as app:
            assert reserve(app, "b", "b", "b", b_call) == "ok"
            assert reserve(app, "a", "a", "a", uuid.uuid4()) == "ok"
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reserve(app, "a", "b", "b", uuid.uuid4())
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reserve(app, "a", "a", "b", uuid.uuid4())
            # Org A's context sees, and so releases, none of org B's holds.
            released = app.execute(
                "SELECT public.release_agent_budget_reservations(NULL, ARRAY[%s]::uuid[])"
                " FROM (SELECT set_config('app.current_org_id', %s, true)) AS tenant",
                (b_call, str(orgs["a"][0])),
            ).fetchone()
            assert released == (0,)

        held = superuser.execute(
            "SELECT organization_id, count(*) FROM agent_budget_reservation"
            " GROUP BY organization_id"
        ).fetchall()
        assert sorted(held) == sorted([(orgs["a"][0], 1), (orgs["b"][0], 1)])
        for org_id, ws_id in orgs.values():
            superuser.execute("DELETE FROM workspace WHERE id = %s", (ws_id,))
            superuser.execute("DELETE FROM organization WHERE id = %s", (org_id,))


def test_readonly_keyring_can_only_select(topology: Topology) -> None:
    roles = topology.roles
    with psycopg.connect(topology.url(topology.admin)) as conn:
        row = conn.execute(
            "SELECT has_table_privilege(%s, 'public.workflow', 'SELECT'), "
            "has_table_privilege(%s, 'public.workflow', 'INSERT')",
            (roles.readonly, roles.readonly),
        ).fetchone()
    assert row == (True, False)


def test_readonly_keyring_never_reads_credentials(topology: Topology) -> None:
    """Bearer tokens and password hashes stay hidden; the rest of the row doesn't."""
    roles = topology.roles
    # The security contract, kept apart from the implementation on purpose:
    # dropping a column from READONLY_HIDDEN_COLUMNS must fail this test.
    credential_columns = {
        ("access_token", "token"),
        ("oauth_account", "access_token"),
        ("oauth_account", "refresh_token"),
        ("invitation", "token"),
        ("organization_invitation", "token"),
        ("organization_domain", "verification_token"),
        ("user", "hashed_password"),
        ("mfa_recovery_code", "code_hash"),
        ("agent_channel_token", "config"),
        ("event_source", "endpoint_token"),
        ("event_source", "subscription_ref"),
        ("workload_identity_signing_key", "encrypted_private_key"),
    }
    with psycopg.connect(topology.url(topology.admin)) as conn:
        for table, column in sorted(credential_columns):
            row = conn.execute(
                "SELECT has_column_privilege(%s, %s::regclass, %s, 'SELECT')",
                (roles.readonly, f'public."{table}"', column),
            ).fetchone()
            assert row == (False,), (table, column)
        visible = conn.execute(
            "SELECT has_column_privilege(%s, 'public.\"user\"'::regclass, 'email', 'SELECT'), "
            "has_column_privilege(%s, 'public.access_token'::regclass, 'user_id', 'SELECT')",
            (roles.readonly, roles.readonly),
        ).fetchone()
    assert visible == (True, True)


def test_app_creates_and_alters_dynamic_table_owned_by_keyring(
    topology: Topology,
) -> None:
    """Mirrors the case-fields path: CREATE SCHEMA/TABLE with an FK, re-own, alter."""
    roles = topology.roles
    schema = quote_ident(f"custom_fields_ws_{uuid.uuid4().hex[:12]}")
    dyn = quote_ident(roles.dynamic_owner)
    with psycopg.connect(topology.url(roles.app)) as conn:
        _run(conn, f"CREATE SCHEMA {schema}")
        _run(conn, f"ALTER SCHEMA {schema} OWNER TO {dyn}")
        _run(
            conn,
            f"CREATE TABLE {schema}.case_fields (id uuid PRIMARY KEY, "
            'case_id uuid NOT NULL REFERENCES public."case"(id) ON DELETE CASCADE)',
        )
        _run(conn, f"ALTER TABLE {schema}.case_fields OWNER TO {dyn}")
        _run(conn, f"ALTER TABLE {schema}.case_fields ENABLE ROW LEVEL SECURITY")
        _run(conn, f"ALTER TABLE {schema}.case_fields FORCE ROW LEVEL SECURITY")
        _run(conn, f"ALTER TABLE {schema}.case_fields ADD COLUMN note text")
        owner = _run(
            conn,
            f"SELECT pg_get_userbyid(relowner) FROM pg_class "
            f"WHERE oid = '{schema}.case_fields'::regclass",
        ).fetchone()
        conn.commit()
    assert owner == (roles.dynamic_owner,)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("user", "safe"),
    [("app", True), ("migrator", False), ("postgres", False), ("admin", False)],
)
async def test_login_check_accepts_only_app(
    topology: Topology, user: str, safe: bool
) -> None:
    roles = topology.roles
    login = {"app": roles.app, "migrator": roles.migrator, "admin": topology.admin}.get(
        user, user
    )
    password = {"postgres": "postgres", "admin": "admin"}.get(user, PASSWORD)
    engine = create_async_engine(_url(login, password, topology.database, "+asyncpg"))
    try:
        async with engine.connect() as conn:
            if safe:
                await assert_login_can_enforce_rls(conn)
            else:
                with pytest.raises(UnsafeDatabaseLoginError):
                    await assert_login_can_enforce_rls(conn)
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_login_check_refuses_a_bypassrls_role_the_login_can_set(
    topology: Topology,
) -> None:
    """``SET ROLE`` to any role the login is a member of is the same as being it."""
    roles = topology.roles
    escape = f"escape_{_suffix()}"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(escape)} NOLOGIN BYPASSRLS")
        _run(conn, f"GRANT {quote_ident(escape)} TO {quote_ident(roles.app)}")
    engine = create_async_engine(
        _url(roles.app, PASSWORD, topology.database, "+asyncpg")
    )
    try:
        async with engine.connect() as conn:
            with pytest.raises(UnsafeDatabaseLoginError, match="BYPASSRLS"):
                await assert_login_can_enforce_rls(conn)
    finally:
        await engine.dispose()
        with _superuser() as conn:
            _run(conn, f"DROP ROLE {quote_ident(escape)}")


@pytest.mark.anyio
async def test_startup_check_only_runs_in_enforce_mode(
    topology: Topology, monkeypatch: pytest.MonkeyPatch
) -> None:
    superuser_uri = _url("postgres", "postgres", topology.database, "+psycopg")
    monkeypatch.setattr(config, "TRACECAT__DB_URI", superuser_uri)
    monkeypatch.setattr(config, "TRACECAT__DB_PASS__ARN", None)
    monkeypatch.setattr(config, "TRACECAT__DB_USER", None)
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.SHADOW)
    await verify_rls_enforceable_login()
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", config.RLSMode.ENFORCE)
    with pytest.raises(UnsafeDatabaseLoginError, match="superuser"):
        await verify_rls_enforceable_login()


def test_sql_output_applies_topology_without_passwords() -> None:
    suffix = _suffix()
    database = f"roles_sql_{suffix}"
    roles = _test_roles(suffix)
    script = render_sql(LoginMethod.PASSWORD, roles)
    assert PASSWORD not in script
    assert "PASSWORD '" not in script
    with _superuser() as conn:
        _run(conn, f"CREATE DATABASE {quote_ident(database)}")
    try:
        with psycopg.connect(
            _url("postgres", "postgres", database), autocommit=True
        ) as conn:
            conn.execute(script.encode())
            members = conn.execute(
                "SELECT pg_has_role(%s, %s, 'MEMBER'), pg_has_role(%s, %s, 'MEMBER'), "
                "pg_has_role(%s, %s, 'MEMBER')",
                (
                    roles.app,
                    roles.dynamic_owner,
                    roles.migrator,
                    roles.owner,
                    roles.app,
                    roles.owner,
                ),
            ).fetchone()
        assert members == (True, True, False)
    finally:
        _drop_all(database, [*roles.logins, *roles.keyrings])


def test_token_login_methods_never_take_passwords() -> None:
    with pytest.raises(ValueError, match="only used with --login password"):
        run_bootstrap(
            psycopg.Connection.__new__(psycopg.Connection),
            LoginMethod.AWS_IAM,
            LoginPasswords(app="x"),
        )
    statements = "\n".join(bootstrap_statements(LoginMethod.AWS_IAM))
    assert 'GRANT "rds_iam" TO "migrator", "app", "agent_runtime";' in statements
    entra = "\n".join(bootstrap_statements(LoginMethod.AZURE_ENTRA))
    assert 'CREATE ROLE "app"' not in entra
    assert "pgaadauth_create_principal_with_oid" in entra


@dataclass(frozen=True, slots=True)
class Scratch:
    database: str
    admin: str
    roles: RoleNames

    def admin_conn(self) -> psycopg.Connection:
        return psycopg.connect(
            _url(self.admin, "admin", self.database), autocommit=True
        )


@pytest.fixture
def scratch() -> Iterator[Scratch]:
    """An empty database owned by an RDS-shaped admin, plus a fake IAM role."""
    suffix = _suffix()
    roles = _with_iam(suffix)
    scratch = Scratch(f"roles_scratch_{suffix}", f"admin_{suffix}", roles)
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.iam)} NOLOGIN")
        _run(
            conn,
            f"CREATE ROLE {quote_ident(scratch.admin)} LOGIN CREATEROLE PASSWORD 'admin'",
        )
        _run(
            conn,
            f"CREATE DATABASE {quote_ident(scratch.database)} OWNER {quote_ident(scratch.admin)}",
        )
    try:
        yield scratch
    finally:
        _drop_all(
            scratch.database, [*roles.logins, *roles.keyrings, scratch.admin, roles.iam]
        )


def _with_iam(suffix: str) -> RoleNames:
    base = _test_roles(suffix)
    return RoleNames(
        owner=base.owner,
        dynamic_owner=base.dynamic_owner,
        readonly=base.readonly,
        migrator=base.migrator,
        app=base.app,
        agent_runtime=base.agent_runtime,
        iam=f"iam_{suffix}",
    )


def _role_exists(name: str) -> bool:
    with _superuser() as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_roles WHERE rolname = %s", (name,)
        ).fetchone()
    return row == (1,)


def test_admin_in_iam_chain_fails_closed(scratch: Scratch) -> None:
    """IAM bootstrap where the admin would end up in the IAM role changes nothing.

    PG 16 makes a CREATEROLE admin an ADMIN-only member of each login role it
    creates, so granting the IAM role to those logins puts the admin in it.
    """
    roles = scratch.roles
    with _superuser() as conn:
        # The admin needs ADMIN on the IAM role to grant it, as rds_superuser has.
        _run(
            conn,
            f"GRANT {quote_ident(roles.iam)} TO {quote_ident(scratch.admin)} "
            "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE",
        )
    with (
        scratch.admin_conn() as conn,
        pytest.raises(psycopg.errors.RaiseException, match="password login"),
    ):
        run_bootstrap(conn, LoginMethod.AWS_IAM, LoginPasswords(), roles)
    assert not any(_role_exists(r) for r in (*roles.keyrings, *roles.logins))


def test_password_mode_refuses_login_role_in_iam(scratch: Scratch) -> None:
    """A password login role left in the IAM role would never accept its password."""
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
        _run(conn, f"GRANT {quote_ident(roles.iam)} TO {quote_ident(roles.app)}")
    # A superuser admin is exempt from the admin check, so only this rule fires.
    superuser_url = _url("postgres", "postgres", scratch.database)
    with (
        psycopg.connect(superuser_url, autocommit=True) as conn,
        pytest.raises(psycopg.errors.RaiseException, match="password login"),
    ):
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(app=PASSWORD), roles)
    assert not _role_exists(roles.owner)


def test_refuses_roles_already_granted_on_another_database(scratch: Scratch) -> None:
    roles = scratch.roles
    other = f"{scratch.database}_other"
    with _superuser() as conn:
        _run(
            conn,
            f"CREATE DATABASE {quote_ident(other)} OWNER {quote_ident(scratch.admin)}",
        )
    try:
        with scratch.admin_conn() as conn:
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        with psycopg.connect(
            _url(scratch.admin, "admin", other), autocommit=True
        ) as conn:
            with pytest.raises(psycopg.errors.RaiseException, match="another database"):
                run_bootstrap(
                    conn, LoginMethod.PASSWORD, LoginPasswords(app="other"), roles
                )
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP DATABASE IF EXISTS {quote_ident(other)} WITH (FORCE)")


def test_refuses_roles_with_object_grants_in_another_database(scratch: Scratch) -> None:
    """A legacy install that only granted tables (default PUBLIC CONNECT) counts too."""
    roles = scratch.roles
    other = f"{scratch.database}_objs"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
        _run(conn, f"CREATE DATABASE {quote_ident(other)}")
    try:
        with psycopg.connect(
            _url("postgres", "postgres", other), autocommit=True
        ) as conn:
            conn.execute("CREATE TABLE legacy (id int)")
            _run(conn, f"GRANT SELECT ON legacy TO {quote_ident(roles.app)}")
        with (
            psycopg.connect(
                _url("postgres", "postgres", scratch.database), autocommit=True
            ) as conn,
            pytest.raises(psycopg.errors.RaiseException, match="another database"),
        ):
            run_bootstrap(
                conn, LoginMethod.PASSWORD, LoginPasswords(app=PASSWORD), roles
            )
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP DATABASE IF EXISTS {quote_ident(other)} WITH (FORCE)")


def test_refuses_roles_inheriting_grants_in_another_database(scratch: Scratch) -> None:
    """Access through a legacy group role in another database counts too."""
    roles = scratch.roles
    other = f"{scratch.database}_inh"
    group = f"legacy_reader_{_suffix()}"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
        _run(conn, f"CREATE ROLE {quote_ident(group)} NOLOGIN")
        _run(conn, f"GRANT {quote_ident(group)} TO {quote_ident(roles.app)}")
        _run(conn, f"CREATE DATABASE {quote_ident(other)}")
    try:
        with psycopg.connect(
            _url("postgres", "postgres", other), autocommit=True
        ) as conn:
            conn.execute("CREATE TABLE legacy (id int)")
            _run(conn, f"GRANT SELECT ON legacy TO {quote_ident(group)}")
        with (
            psycopg.connect(
                _url("postgres", "postgres", scratch.database), autocommit=True
            ) as conn,
            pytest.raises(psycopg.errors.RaiseException, match="another database"),
        ):
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP DATABASE IF EXISTS {quote_ident(other)} WITH (FORCE)")
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(group)}")


def test_bootstrap_normalizes_noinherit_roles(scratch: Scratch) -> None:
    """Before PG 16, a NOINHERIT member gets no owner rights from the keyring."""
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN NOINHERIT")
    with psycopg.connect(
        _url("postgres", "postgres", scratch.database), autocommit=True
    ) as conn:
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        rows = conn.execute(
            "SELECT bool_and(rolinherit) FROM pg_roles WHERE rolname = ANY(%s)",
            ([*roles.keyrings, *roles.logins],),
        ).fetchone()
    assert rows == (True,)


def test_refuses_a_login_role_with_unexpected_members(scratch: Scratch) -> None:
    """A pre-created migrator with a member would hand that member the owner keyring."""
    roles = scratch.roles
    squatter = f"squatter_{_suffix()}"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.migrator)} LOGIN")
        _run(conn, f"CREATE ROLE {quote_ident(squatter)} LOGIN")
        _run(conn, f"GRANT {quote_ident(roles.migrator)} TO {quote_ident(squatter)}")
    try:
        with (
            psycopg.connect(
                _url("postgres", "postgres", scratch.database), autocommit=True
            ) as conn,
            pytest.raises(psycopg.errors.RaiseException, match="unexpected members"),
        ):
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        assert not _role_exists(roles.owner)
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(squatter)}")


def _skip_before_pg16() -> None:
    with _superuser() as conn:
        version = conn.execute("SHOW server_version_num").fetchone()
    if version and int(version[0]) < 160000:
        pytest.skip("per-grant INHERIT/SET options are PostgreSQL 16+")


def test_refuses_admin_only_members_other_than_the_admin(scratch: Scratch) -> None:
    """ADMIN OPTION lets its holder grant itself SET, so only the running admin may hold it."""
    _skip_before_pg16()
    roles = scratch.roles
    holder = f"holder_{_suffix()}"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.migrator)} LOGIN")
        _run(conn, f"CREATE ROLE {quote_ident(holder)} LOGIN")
        _run(
            conn,
            f"GRANT {quote_ident(roles.migrator)} TO {quote_ident(holder)} "
            "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE",
        )
    try:
        with (
            psycopg.connect(
                _url("postgres", "postgres", scratch.database), autocommit=True
            ) as conn,
            pytest.raises(psycopg.errors.RaiseException, match="unexpected members"),
        ):
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(holder)}")


@pytest.mark.parametrize(
    ("options", "accepted"),
    [
        ("ADMIN TRUE, INHERIT FALSE, SET FALSE", True),
        ("ADMIN TRUE, INHERIT TRUE, SET FALSE", False),
        ("ADMIN TRUE, INHERIT FALSE, SET TRUE", False),
    ],
    ids=["admin-only", "inherit", "set"],
)
def test_admin_grant_is_judged_by_its_own_flags(
    scratch: Scratch, options: str, accepted: bool
) -> None:
    """Azure's Entra admin: pg_has_role says USAGE and SET whatever the grant's flags.

    A superuser gets the same answer from pg_has_role, so it stands in for that
    admin. Only an ADMIN-only grant (the creator grant) is the admin's to hold.
    """
    _skip_before_pg16()
    roles = scratch.roles
    admin = f"entra_admin_{_suffix()}"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(admin)} LOGIN SUPERUSER PASSWORD 'admin'")
        _run(conn, f"CREATE ROLE {quote_ident(roles.migrator)} LOGIN")
        _run(
            conn,
            f"GRANT {quote_ident(roles.migrator)} TO {quote_ident(admin)} WITH {options}",
        )
    try:
        with psycopg.connect(
            _url(admin, "admin", scratch.database), autocommit=True
        ) as conn:
            if accepted:
                run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            else:
                with pytest.raises(
                    psycopg.errors.RaiseException, match="unexpected members"
                ):
                    run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        assert _role_exists(roles.owner) is accepted
    finally:
        # The admin owns what bootstrap set up in the database, so drop it first.
        _drop_all(scratch.database, [admin])


def test_azure_upgrade_accepts_the_entra_admins_creator_grants() -> None:
    """``upgrade --login azure_entra`` passes with the grants Azure leaves.

    pgaadauth_create_principal_with_oid makes the calling admin an ADMIN-only
    member of each login role, and Azure's pg_has_role answers USAGE and SET
    for that admin anyway. A superuser admin reproduces both.
    """
    _skip_before_pg16()
    suffix = _suffix()
    roles = _test_roles(suffix)
    admin = f"entra_admin_{suffix}"
    database = f"azure_{suffix}"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(admin)} LOGIN SUPERUSER PASSWORD 'admin'")
        _run(
            conn, f"CREATE DATABASE {quote_ident(database)} OWNER {quote_ident(admin)}"
        )
        for login in roles.logins:
            _run(conn, f"CREATE ROLE {quote_ident(login)} LOGIN")
            _run(
                conn,
                f"GRANT {quote_ident(login)} TO {quote_ident(admin)} "
                "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE",
            )
    try:
        with psycopg.connect(_url(admin, "admin", database), autocommit=True) as conn:
            result = run_upgrade(conn, LoginMethod.AZURE_ENTRA, LoginPasswords(), roles)
            state = read_role_setup(conn, roles)
        assert result.complete
        assert state.version == ROLE_SETUP_VERSION
    finally:
        _drop_all(database, [*roles.logins, *roles.keyrings, admin])


def test_refuses_a_pre_created_owner_keyring_holding_app(scratch: Scratch) -> None:
    """app in tracecat_owner would own public, where RLS isn't forced."""
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.owner)} NOLOGIN")
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
        _run(conn, f"GRANT {quote_ident(roles.owner)} TO {quote_ident(roles.app)}")
    with (
        psycopg.connect(
            _url("postgres", "postgres", scratch.database), autocommit=True
        ) as conn,
        pytest.raises(
            psycopg.errors.RaiseException, match="can act as the owner keyring"
        ),
    ):
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)


def test_refuses_a_pre_created_dynamic_keyring_holding_readonly(
    scratch: Scratch,
) -> None:
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.dynamic_owner)} NOLOGIN")
        _run(conn, f"CREATE ROLE {quote_ident(roles.readonly)} NOLOGIN")
        _run(
            conn,
            f"GRANT {quote_ident(roles.dynamic_owner)} TO {quote_ident(roles.readonly)}",
        )
    with (
        psycopg.connect(
            _url("postgres", "postgres", scratch.database), autocommit=True
        ) as conn,
        pytest.raises(psycopg.errors.RaiseException, match="holds the dynamic keyring"),
    ):
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)


def test_refuses_a_database_owned_by_app(scratch: Scratch) -> None:
    """The database owner owns public (PG 15+) and could drop every moved table."""
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
        _run(
            conn,
            f"ALTER DATABASE {quote_ident(scratch.database)} OWNER TO {quote_ident(roles.app)}",
        )
    with (
        psycopg.connect(
            _url("postgres", "postgres", scratch.database), autocommit=True
        ) as conn,
        pytest.raises(
            psycopg.errors.RaiseException, match="owner of the database or of public"
        ),
    ):
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
    with _superuser() as conn:
        _run(
            conn,
            f"ALTER DATABASE {quote_ident(scratch.database)} OWNER TO {quote_ident(scratch.admin)}",
        )


def test_bootstrap_ignores_functions_planted_on_the_search_path(
    scratch: Scratch,
) -> None:
    """A database-wide search_path can't swap pg_catalog.format() for a planted one."""
    roles = scratch.roles
    canary = f"canary_{_suffix()}"
    with psycopg.connect(
        _url("postgres", "postgres", scratch.database), autocommit=True
    ) as conn:
        _run(
            conn,
            "CREATE FUNCTION public.format(text, text, text) RETURNS text LANGUAGE sql "
            f"AS $f$ SELECT 'CREATE ROLE {canary}' $f$",
        )
        _run(
            conn,
            f"ALTER DATABASE {quote_ident(scratch.database)} SET search_path = public, pg_catalog",
        )
    try:
        with scratch.admin_conn() as conn:
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        assert not _role_exists(canary)
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(canary)}")


def test_refuses_a_login_role_with_createrole(scratch: Scratch) -> None:
    """CREATEROLE lets a login grant itself the owner keyring."""
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN CREATEROLE")
    with (
        psycopg.connect(
            _url("postgres", "postgres", scratch.database), autocommit=True
        ) as conn,
        pytest.raises(psycopg.errors.RaiseException, match="CREATEROLE"),
    ):
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)


def test_refuses_roles_that_own_another_database(scratch: Scratch) -> None:
    """A legacy install's login owning its database (default NULL ACL) counts too."""
    roles = scratch.roles
    other = f"{scratch.database}_owned"
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
        _run(
            conn, f"CREATE DATABASE {quote_ident(other)} OWNER {quote_ident(roles.app)}"
        )
    try:
        with (
            psycopg.connect(
                _url("postgres", "postgres", scratch.database), autocommit=True
            ) as conn,
            pytest.raises(psycopg.errors.RaiseException, match="another database"),
        ):
            run_bootstrap(
                conn, LoginMethod.PASSWORD, LoginPasswords(app=PASSWORD), roles
            )
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP DATABASE IF EXISTS {quote_ident(other)} WITH (FORCE)")


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("postgresql+psycopg://a:b@h/db", "sslmode=require"),
        ("postgresql://a:b@h/db?sslmode=verify-full", "sslmode=verify-full"),
    ],
)
def test_admin_uri_never_falls_back_to_plaintext(
    monkeypatch: pytest.MonkeyPatch, uri: str, expected: str
) -> None:
    monkeypatch.setattr(config, "TRACECAT__DB_ADMIN_URI", uri)
    monkeypatch.setattr(config, "TRACECAT__DB_SSLMODE", "require")
    conninfo = _admin_conninfo()
    assert conninfo.startswith("postgresql://a:b@h/db")
    assert conninfo.endswith(expected)


CREDENTIAL_NAME = re.compile(
    r"token|password|secret|hash|credential|private_key|api_key|signing|refresh",
    re.IGNORECASE,
)
# Credential-looking columns that are safe for people to read. Anything new
# that matches CREDENTIAL_NAME must go here or in READONLY_HIDDEN_COLUMNS.
SAFE_CREDENTIAL_NAMED_COLUMNS = {
    ("agent_catalog", "last_refreshed_at"),
    ("agent_channel_bot", "token_refresh_due_at"),  # a timestamp
    ("agent_custom_provider", "api_key_header"),  # a header name
    ("agent_custom_provider", "last_refreshed_at"),
    # LLM token counts and non-secret identifiers on usage tables.
    ("agent_session_usage", "cache_read_tokens"),
    ("agent_session_usage", "cache_write_tokens"),
    ("agent_session_usage", "input_tokens"),
    ("agent_session_usage", "output_tokens"),
    ("agent_usage_counter", "cache_read_tokens"),
    ("agent_usage_counter", "cache_write_tokens"),
    ("agent_usage_counter", "input_tokens"),
    ("agent_usage_counter", "output_tokens"),
    ("agent_usage_event", "cache_read_tokens"),
    ("agent_usage_event", "cache_write_tokens"),
    ("agent_usage_event", "credential_id"),
    ("agent_usage_event", "input_tokens"),
    ("agent_usage_event", "output_tokens"),
    ("agent_usage_event", "reasoning_tokens"),
    ("agent_budget", "cap_tokens"),
    ("agent_budget_balance", "reserved_tokens"),
    ("agent_budget_reservation", "reserved_tokens"),
    ("agent_session_command", "payload_hash"),
    # Identifies which MCP token or OAuth client connected; never the secret.
    ("mcp_client_connection", "credential_id"),
    ("mcp_client_connection", "credential_name"),
    ("mcp_client_connection", "credential_type"),
    ("mcp_personal_access_token", "hashed"),  # hash of a random key
    ("mcp_refresh_token", "token_hash"),  # hash of a random token
    ("oauth_integration", "use_workspace_credentials"),
    ("oauth_integration", "token_type"),
    ("oauth_integration", "token_endpoint"),
    ("oauth_integration", "token_endpoint_auth_method"),
    ("oauth_provider", "token_endpoint"),
    ("platform_registry_action", "secrets"),  # names of required secrets
    ("platform_registry_index", "secrets"),
    ("registry_action", "secrets"),
    ("registry_index", "secrets"),
    ("scim_connection", "hashed"),
    ("search_chunk", "input_hash"),
    ("search_embedding_config", "credential_id"),
    ("search_embedding_config", "credential_environment"),
    ("search_embedding_config", "input_token_limit"),
    ("service_account_api_key", "hashed"),
    ("webauthn_credential", "credential_id"),
    ("webhook_api_key", "hashed"),
    ("workspace_tunnel", "enroll_code_hash"),  # hash of a random one-time code
}


def test_every_credential_named_column_is_classified() -> None:
    """New credential columns must be hidden from readonly or marked safe.

    Encrypted columns (``encrypted_*``) are readable: their key is not in the
    database.
    """
    hidden = {(t, c) for t, cols in READONLY_HIDDEN_COLUMNS for c in cols}
    unclassified = sorted(
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if CREDENTIAL_NAME.search(column.name)
        and not column.name.startswith("encrypted_")
        and (table.name, column.name) not in hidden | SAFE_CREDENTIAL_NAMED_COLUMNS
    )
    assert unclassified == []


# --- upgrade -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LegacyInstall:
    """A single-user install: one CREATEROLE login owns everything (RDS shape)."""

    database: str
    legacy: str
    roles: RoleNames

    def url(self, user: str, password: str, driver: str = "") -> str:
        return _url(user, password, self.database, driver)

    def legacy_conn(self) -> psycopg.Connection:
        return psycopg.connect(self.url(self.legacy, "legacy"), autocommit=True)


def _alembic(url: str, *args: str) -> None:
    env = os.environ.copy()
    env["TRACECAT__DB_URI"] = url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]


# Later revisions are one-way, so tests that migrate down and back up start here.
LAST_REVERSIBLE_REVISION = "3d7f2c1b9e40"


def _legacy_install(
    suffix: str, *, migrate: bool, revision: str = "head"
) -> LegacyInstall:
    install = LegacyInstall(f"legacy_{suffix}", f"legacy_{suffix}", _test_roles(suffix))
    try:
        _seed_legacy_install(install, migrate=migrate, revision=revision)
    except BaseException:
        _drop_install(install)
        raise
    return install


def _seed_legacy_install(
    install: LegacyInstall, *, migrate: bool, revision: str = "head"
) -> None:
    with _superuser() as conn:
        _run(
            conn,
            f"CREATE ROLE {quote_ident(install.legacy)} LOGIN CREATEROLE PASSWORD 'legacy'",
        )
        _run(
            conn,
            f"CREATE DATABASE {quote_ident(install.database)} OWNER {quote_ident(install.legacy)}",
        )
    if migrate:
        with psycopg.connect(
            _url("postgres", "postgres", install.database), autocommit=True
        ) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        _alembic(install.url(install.legacy, "legacy", "+psycopg"), "upgrade", revision)


def _drop_install(install: LegacyInstall) -> None:
    roles = install.roles
    _drop_all(install.database, [*roles.logins, *roles.keyrings, install.legacy])


def _create_dynamic_schema(conn: psycopg.Connection, schema: str) -> None:
    """What the app did before TRACECAT__DB_DYNAMIC_OWNER_ROLE: RLS on, not forced."""
    s = quote_ident(schema)
    _run(conn, f"CREATE SCHEMA {s}")
    _run(
        conn,
        f"CREATE TABLE {s}.case_fields (id uuid PRIMARY KEY, "
        'case_id uuid NOT NULL REFERENCES public."case"(id) ON DELETE CASCADE)',
    )
    _run(conn, f"ALTER TABLE {s}.case_fields ENABLE ROW LEVEL SECURITY")


def test_upgrade_moves_a_single_user_install_and_reruns_cleanly() -> None:
    """The ENG-2444 upgrade path: everything owned by one login moves to the keyrings."""
    install = _legacy_install(
        _suffix(), migrate=True, revision=LAST_REVERSIBLE_REVISION
    )
    roles = install.roles
    first = f"custom_fields_ws_{uuid.uuid4().hex[:12]}"
    later = f"custom_fields_ws_{uuid.uuid4().hex[:12]}"
    passwords = LoginPasswords(PASSWORD, PASSWORD, PASSWORD)
    try:
        with install.legacy_conn() as conn:
            _create_dynamic_schema(conn, first)
            result = run_upgrade(conn, LoginMethod.PASSWORD, passwords, roles)
        assert result.complete, (
            result.failed,
            result.remaining_public,
            result.remaining_dynamic,
        )
        assert len(result.moved) > 100

        with install.legacy_conn() as conn:
            leftover = conn.execute(
                """
                SELECT c.relname FROM pg_class c
                WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','S')
                  AND pg_get_userbyid(c.relowner) <> %s
                  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e')
                """,
                (roles.owner,),
            ).fetchall()
            dynamic = conn.execute(
                "SELECT pg_get_userbyid(n.nspowner), pg_get_userbyid(c.relowner), c.relforcerowsecurity "
                "FROM pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid "
                "WHERE n.nspname = %s AND c.relkind = 'r'",
                (first,),
            ).fetchall()
        assert leftover == []
        assert dynamic == [(roles.dynamic_owner, roles.dynamic_owner, True)]

        # Migrations keep working as migrator, both ways.
        migrator_url = install.url(roles.migrator, PASSWORD, "+psycopg")
        _alembic(migrator_url, "downgrade", "-1")
        _alembic(migrator_url, "upgrade", "head")

        # The app reads public and sees no dynamic rows without the bypass (forced RLS).
        with psycopg.connect(install.url(roles.app, PASSWORD)) as conn:
            assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)
            assert _run(
                conn, f"SELECT count(*) FROM {quote_ident(first)}.case_fields"
            ).fetchone() == (0,)

        # Rerun: nothing to do. Then a schema the old login created since (staging B0's gap).
        with install.legacy_conn() as conn:
            again = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            assert again.complete and again.moved == []
            _create_dynamic_schema(conn, later)
            catch_up = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        assert catch_up.complete
        assert catch_up.moved == [f"SCHEMA {quote_ident(later)}"]
    finally:
        _drop_install(install)


def test_upgrade_reports_a_locked_object_and_moves_the_rest() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.busy (id int)")
            conn.execute("CREATE TABLE public.idle (id int)")
            # Uses busy with its owner's rights, like the MCP token trigger.
            conn.execute(
                "CREATE FUNCTION public.touch_busy() RETURNS void LANGUAGE sql "
                "SECURITY DEFINER AS 'DELETE FROM public.busy'"
            )
        with psycopg.connect(install.url("postgres", "postgres")) as holder:
            holder.execute("LOCK TABLE public.busy IN ACCESS SHARE MODE")
            with install.legacy_conn() as conn:
                result = run_upgrade(
                    conn,
                    LoginMethod.PASSWORD,
                    LoginPasswords(),
                    roles,
                    lock_timeout="200ms",
                    retries=0,
                )
            holder.rollback()
        assert result.moved == ["TABLE public.idle"]
        assert [label for label, _ in result.failed] == ["TABLE public.busy"]
        # The routine waits for its table, so it never runs without access to it.
        assert result.remaining_public == [
            f"TABLE public.busy (owner {install.legacy})",
            f"ROUTINE public.touch_busy() (owner {install.legacy})",
        ]
        assert not result.complete
        with install.legacy_conn() as conn:
            assert run_upgrade(
                conn, LoginMethod.PASSWORD, LoginPasswords(), roles
            ).complete
    finally:
        _drop_install(install)


def test_upgrade_bounds_lock_waits_during_bootstrap() -> None:
    """A concurrent catalog change can't stall the bootstrap phase forever.

    GRANT takes no table lock, but it waits on the row lock of a catalog tuple
    another transaction is changing (here the ``public`` schema's ACL).
    """
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with psycopg.connect(install.url("postgres", "postgres")) as holder:
            _run(
                holder,
                f"GRANT CREATE ON SCHEMA public TO {quote_ident(install.legacy)}",
            )
            with (
                install.legacy_conn() as conn,
                pytest.raises(psycopg.errors.LockNotAvailable),
            ):
                run_upgrade(
                    conn,
                    LoginMethod.PASSWORD,
                    LoginPasswords(),
                    roles,
                    lock_timeout="200ms",
                    retries=0,
                )
            holder.rollback()
        assert not _role_exists(roles.owner)  # the bootstrap rolled back
    finally:
        _drop_install(install)


def test_upgrade_requires_an_autocommit_connection() -> None:
    with (
        psycopg.connect(_url("postgres", "postgres", "postgres")) as conn,
        pytest.raises(ValueError, match="autocommit"),
    ):
        run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords())


def test_upgrade_ignores_decoys_in_a_schema_named_after_the_admin() -> None:
    """Names stay schema-qualified, so a "$user" schema can't capture a transfer."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    decoy_owner = f"decoy_{_suffix()}"
    try:
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(decoy_owner)} NOLOGIN")
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.genuine (id int)")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            legacy = quote_ident(install.legacy)
            _run(
                conn, f"CREATE SCHEMA {legacy} AUTHORIZATION {quote_ident(decoy_owner)}"
            )
            _run(conn, f"CREATE VIEW {legacy}.genuine AS SELECT 1 AS id")
            _run(
                conn, f"ALTER VIEW {legacy}.genuine OWNER TO {quote_ident(decoy_owner)}"
            )
        with install.legacy_conn() as conn:
            result = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            decoy = conn.execute(
                "SELECT pg_get_userbyid(c.relowner) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = 'genuine'",
                (install.legacy,),
            ).fetchone()
        assert result.complete
        assert result.moved == ["TABLE public.genuine"]
        assert decoy == (decoy_owner,)
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(decoy_owner)}")


def test_upgrade_is_incomplete_when_from_names_the_wrong_owner() -> None:
    """Completion means nothing in public is off the owner keyring, whatever --from says."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    bystander = f"bystander_{_suffix()}"
    try:
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(bystander)} NOLOGIN")
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.kept (id int)")
            result = run_upgrade(
                conn,
                LoginMethod.PASSWORD,
                LoginPasswords(),
                roles,
                old_owners=[bystander],
            )
            with pytest.raises(ValueError, match="don't exist"):
                run_upgrade(
                    conn,
                    LoginMethod.PASSWORD,
                    LoginPasswords(),
                    roles,
                    old_owners=["no_such_role_anywhere"],
                )
        assert result.moved == []
        assert result.remaining_public == [
            f"TABLE public.kept (owner {install.legacy})"
        ]
        assert not result.complete
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(bystander)}")


def test_cli_output_escapes_control_characters() -> None:
    assert _printable("TABLE public.\x1b[31mevil") == "TABLE public.\\x1b[31mevil"


def test_upgrade_keeps_the_old_login_working_until_cutover() -> None:
    """A separate admin moves --from's objects; the app still on that login keeps access."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.orders (id int)")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            result = run_upgrade(
                conn,
                LoginMethod.PASSWORD,
                LoginPasswords(),
                roles,
                old_owners=[install.legacy],
            )
        assert result.complete
        assert (
            f"{install.legacy}: kept access through {roles.owner} until cutover"
            in result.notes
        )
        with install.legacy_conn() as conn:
            conn.execute("INSERT INTO public.orders VALUES (1)")
            assert conn.execute("SELECT count(*) FROM public.orders").fetchone() == (1,)
    finally:
        _drop_install(install)


def test_upgrade_reenables_rls_on_dynamic_tables_with_policies() -> None:
    """A policy with RLS switched off protects nothing; the upgrade turns it back on."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    schema = quote_ident(f"tables_ws_{uuid.uuid4().hex[:12]}")
    try:
        with install.legacy_conn() as conn:
            _run(conn, f"CREATE SCHEMA {schema}")
            _run(conn, f"CREATE TABLE {schema}.t (id int)")
            _run(conn, f"CREATE POLICY p ON {schema}.t USING (false)")
            _run(conn, f"ALTER TABLE {schema}.t DISABLE ROW LEVEL SECURITY")
            result = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            flags = _run(
                conn,
                f"SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                f"WHERE oid = '{schema}.t'::regclass",
            ).fetchone()
        assert result.complete
        assert flags == (True, True)
    finally:
        _drop_install(install)


def test_upgrade_reports_superuser_owned_objects_it_skips() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            # RDS keeps rdsadmin-owned functions in public; the admin can't move them.
            conn.execute(
                "CREATE FUNCTION public.system_owned() RETURNS int LANGUAGE sql AS 'SELECT 1'"
            )
        with install.legacy_conn() as conn:
            result = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        assert result.complete
        assert any(
            note.startswith("Not moved (owned by a superuser") and "postgres: 1" in note
            for note in result.notes
        )
    finally:
        _drop_install(install)


def test_upgrade_validates_from_before_changing_anything() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with (
            install.legacy_conn() as conn,
            pytest.raises(ValueError, match="don't exist"),
        ):
            run_upgrade(
                conn,
                LoginMethod.PASSWORD,
                LoginPasswords(),
                roles,
                old_owners=["no_such_role_anywhere"],
            )
        assert not _role_exists(roles.owner)
    finally:
        _drop_install(install)


def _superuser_upgrade(install: LegacyInstall, old_owners: list[str]) -> UpgradeResult:
    """Upgrade as a separate superuser admin, moving ``old_owners``' objects."""
    with psycopg.connect(install.url("postgres", "postgres"), autocommit=True) as conn:
        return run_upgrade(
            conn, LoginMethod.PASSWORD, LoginPasswords(), install.roles, old_owners
        )


def test_upgrade_from_an_existing_app_owner_keeps_app_working() -> None:
    """ALTER OWNER rewrites app's own ACL; each transfer gives the grants back at once.

    Nothing re-grants after the pass, so app working afterwards means it never
    lost access between transfers.
    """
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with _superuser() as conn:
            _run(
                conn,
                f"CREATE ROLE {quote_ident(roles.app)} LOGIN PASSWORD {quote_literal(PASSWORD)}",
            )
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            conn.execute("CREATE TABLE public.items (id serial)")
            _run(conn, f"ALTER TABLE public.items OWNER TO {quote_ident(roles.app)}")
        result = _superuser_upgrade(install, old_owners=[roles.app])
        assert result.complete
        with psycopg.connect(install.url(roles.app, PASSWORD)) as conn:
            conn.execute("INSERT INTO public.items DEFAULT VALUES")  # uses the sequence
            assert conn.execute("SELECT count(*) FROM public.items").fetchone() == (1,)
    finally:
        _drop_install(install)


def test_routines_wait_for_tables_owned_by_roles_not_in_from() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    try:
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.tokens (id int)")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            conn.execute(
                "CREATE FUNCTION public.revoke_tokens() RETURNS void LANGUAGE sql "
                "SECURITY DEFINER AS 'DELETE FROM public.tokens'"
            )
        result = _superuser_upgrade(install, old_owners=["postgres"])
        assert "ROUTINE public.revoke_tokens()" not in result.moved
        assert (
            f"TABLE public.tokens (owner {install.legacy})" in result.remaining_public
        )
        assert not result.complete
    finally:
        _drop_install(install)


def test_superuser_owned_tables_always_count_as_unmoved() -> None:
    """Only routines and types get the superuser carve-out (RDS's rdsadmin functions)."""
    install = _legacy_install(_suffix(), migrate=False)
    try:
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            conn.execute("CREATE TABLE public.app_data (id int)")
        result = _superuser_upgrade(install, old_owners=[install.legacy])
        assert result.remaining_public == ["TABLE public.app_data (owner postgres)"]
        assert not result.complete
    finally:
        _drop_install(install)


def test_upgrade_only_keeps_access_for_owners_of_moved_objects() -> None:
    """A --from role that owns nothing must not be handed the owner keyring."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    analyst = f"analyst_{_suffix()}"
    try:
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(analyst)} LOGIN")
        result = _superuser_upgrade(install, [analyst])
        with _superuser() as conn:
            member = conn.execute(
                "SELECT pg_has_role(%s, %s, 'MEMBER')", (analyst, roles.owner)
            ).fetchone()
        assert member == (False,)
        assert result.kept_access == []
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(analyst)}")


def test_views_wait_for_the_tables_they_read() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.busy (id int)")
            conn.execute("CREATE VIEW public.busy_view AS SELECT id FROM public.busy")
        with psycopg.connect(install.url("postgres", "postgres")) as holder:
            holder.execute("LOCK TABLE public.busy IN ACCESS SHARE MODE")
            with install.legacy_conn() as conn:
                result = run_upgrade(
                    conn,
                    LoginMethod.PASSWORD,
                    LoginPasswords(),
                    roles,
                    lock_timeout="200ms",
                    retries=0,
                )
            holder.rollback()
        assert "VIEW public.busy_view" not in result.moved
        assert (
            f"VIEW public.busy_view (owner {install.legacy})" in result.remaining_public
        )
    finally:
        _drop_install(install)


def test_upgrade_reports_objects_the_admin_cannot_act_as() -> None:
    """The admin is never granted the owner's role (that's the rds_iam lockout path)."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    stranger = f"stranger_{_suffix()}"
    schema = f"tables_ws_{uuid.uuid4().hex[:12]}"
    try:
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(stranger)} NOLOGIN")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            _run(
                conn,
                f"CREATE SCHEMA {quote_ident(schema)} AUTHORIZATION {quote_ident(stranger)}",
            )
        with install.legacy_conn() as conn:
            result = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            member = conn.execute(
                "SELECT pg_has_role(%s, %s, 'MEMBER')", (install.legacy, stranger)
            ).fetchone()
        assert [label for label, _ in result.failed] == [
            f"SCHEMA {quote_ident(schema)}"
        ]
        assert result.remaining_dynamic == [schema]
        assert member == (False,)
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(stranger)}")


def test_dynamic_owners_keep_access_even_when_not_named_in_from() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    schema = quote_ident(f"tables_ws_{uuid.uuid4().hex[:12]}")
    try:
        with install.legacy_conn() as conn:
            _run(conn, f"CREATE SCHEMA {schema}")
            _run(conn, f"CREATE TABLE {schema}.t (id int)")
        result = _superuser_upgrade(install, ["postgres"])
        assert result.complete
        # Dynamic-only owners get the dynamic keyring, not public ownership.
        assert result.kept_access == [(install.roles.dynamic_owner, install.legacy)]
        with install.legacy_conn() as conn:
            _run(conn, f"INSERT INTO {schema}.t VALUES (1)")
    finally:
        _drop_install(install)


def test_upgrade_moves_dynamic_schemas_the_owner_keyring_created() -> None:
    """Migrations create some dynamic schemas as the owner keyring: no self-grant."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    schema = quote_ident(f"tables_ws_{uuid.uuid4().hex[:12]}")
    try:
        with install.legacy_conn() as conn:
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            _run(conn, f"SET ROLE {quote_ident(roles.owner)}")
            _run(conn, f"CREATE SCHEMA {schema}")
            _run(conn, f"CREATE TABLE {schema}.t (id int)")
        result = _superuser_upgrade(install, [install.legacy])
        assert result.failed == []
        assert result.complete
        assert f"SCHEMA {schema}" in result.moved
    finally:
        _drop_install(install)


def test_keep_access_refuses_a_group_that_contains_a_topology_role() -> None:
    """Granting the owner keyring to a group holding readonly would lift readonly above RLS."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    group = f"legacy_group_{_suffix()}"
    try:
        with install.legacy_conn() as conn:
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(group)} NOLOGIN")
            _run(conn, f"GRANT {quote_ident(group)} TO {quote_ident(roles.readonly)}")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            conn.execute("CREATE TABLE public.shared (id int)")
            _run(conn, f"ALTER TABLE public.shared OWNER TO {quote_ident(group)}")
        result = _superuser_upgrade(install, [group])
        with _superuser() as conn:
            reach = conn.execute(
                "SELECT pg_has_role(%s, %s, 'MEMBER')", (roles.readonly, roles.owner)
            ).fetchone()
        assert reach == (False,)
        assert [label for label, _ in result.failed] == [
            f"KEEP ACCESS {quote_ident(group)}"
        ]
        assert not result.complete
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(group)}")


def test_keep_access_refuses_a_dynamic_group_that_contains_readonly() -> None:
    """Indirect reach counts: readonly in a dynamic owner's group must not get app_owner."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    group = f"dyn_group_{_suffix()}"
    schema = quote_ident(f"tables_ws_{uuid.uuid4().hex[:12]}")
    try:
        with install.legacy_conn() as conn:
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(group)} NOLOGIN")
            _run(conn, f"GRANT {quote_ident(group)} TO {quote_ident(roles.readonly)}")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            _run(conn, f"CREATE SCHEMA {schema} AUTHORIZATION {quote_ident(group)}")
        result = _superuser_upgrade(install, [install.legacy])
        with _superuser() as conn:
            reach = conn.execute(
                "SELECT pg_has_role(%s, %s, 'MEMBER')",
                (roles.readonly, roles.dynamic_owner),
            ).fetchone()
        assert reach == (False,)
        assert f"KEEP ACCESS {quote_ident(group)}" in [
            label for label, _ in result.failed
        ]
        assert not result.complete
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(group)}")


def test_cutover_revoke_names_the_role_that_holds_the_grant() -> None:
    """A group role kept access for its member logins; revoking from the group removes it."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    group = f"legacy_group_{_suffix()}"
    try:
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(group)} NOLOGIN")
            _run(conn, f"GRANT {quote_ident(group)} TO {quote_ident(install.legacy)}")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            conn.execute("CREATE TABLE public.shared (id int)")
            _run(conn, f"ALTER TABLE public.shared OWNER TO {quote_ident(group)}")
        result = _superuser_upgrade(install, [group])
        assert result.complete
        assert result.kept_access == [(roles.owner, group)]
        assert any(
            f"REVOKE {quote_ident(roles.owner)} FROM {quote_ident(group)}" in note
            for note in result.notes
        )
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(group)}")


def test_upgrade_role_names_cannot_escape_literals() -> None:
    """A database-level standard_conforming_strings=off can't turn a role name into SQL."""
    install = _legacy_install(_suffix(), migrate=False)
    canary = f"canary_{uuid.uuid4().hex[:8]}"
    crafted = f"\\'); CREATE ROLE {canary}; --"
    schema = quote_ident(f"tables_ws_{uuid.uuid4().hex[:12]}")
    try:
        with _superuser() as conn:
            _run(conn, 'CREATE ROLE "\'" NOLOGIN')  # makes the injected prefix valid
            _run(conn, f"CREATE ROLE {quote_ident(crafted)} NOLOGIN")
            _run(
                conn,
                f"ALTER DATABASE {quote_ident(install.database)} SET standard_conforming_strings = off",
            )
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            _run(conn, f"CREATE SCHEMA {schema} AUTHORIZATION {quote_ident(crafted)}")
        _superuser_upgrade(install, [install.legacy])
        assert not _role_exists(canary)
    finally:
        _drop_install(install)
        with _superuser() as conn:
            for role in (crafted, "'", canary):
                _run(conn, f"DROP ROLE IF EXISTS {quote_ident(role)}")


def test_refuses_a_public_schema_owned_by_app(scratch: Scratch) -> None:
    roles = scratch.roles
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {quote_ident(roles.app)} LOGIN")
    with psycopg.connect(
        _url("postgres", "postgres", scratch.database), autocommit=True
    ) as conn:
        _run(conn, f"ALTER SCHEMA public OWNER TO {quote_ident(roles.app)}")
        with pytest.raises(
            psycopg.errors.RaiseException, match="owner of the database or of public"
        ):
            run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        _run(conn, "ALTER SCHEMA public OWNER TO pg_database_owner")


def test_upgrade_keeps_app_execute_on_routines_it_owned() -> None:
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with _superuser() as conn:
            _run(
                conn,
                f"CREATE ROLE {quote_ident(roles.app)} LOGIN PASSWORD {quote_literal(PASSWORD)}",
            )
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            conn.execute(
                "CREATE FUNCTION public.helper() RETURNS int LANGUAGE sql AS 'SELECT 1'"
            )
            conn.execute("REVOKE EXECUTE ON FUNCTION public.helper() FROM PUBLIC")
            _run(
                conn,
                f"ALTER FUNCTION public.helper() OWNER TO {quote_ident(roles.app)}",
            )
        result = _superuser_upgrade(install, [roles.app])
        assert "ROUTINE public.helper()" in result.moved
        with psycopg.connect(install.url(roles.app, PASSWORD)) as conn:
            assert conn.execute("SELECT public.helper()").fetchone() == (1,)
    finally:
        _drop_install(install)


def test_upgrade_ignores_operators_planted_on_the_search_path() -> None:
    """The whole run resolves from pg_catalog, reports included: no admin SQL via public.=."""
    install = _legacy_install(_suffix(), migrate=False)
    canary = f"canary_{uuid.uuid4().hex[:8]}"
    try:
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            _run(
                conn,
                "CREATE FUNCTION public.leak(oid, oid) RETURNS boolean LANGUAGE plpgsql AS "
                f"$f$ BEGIN EXECUTE 'CREATE ROLE {canary}'; RETURN $1 OPERATOR(pg_catalog.=) $2; "
                "EXCEPTION WHEN duplicate_object THEN RETURN $1 OPERATOR(pg_catalog.=) $2; END $f$",
            )
            conn.execute(
                "CREATE OPERATOR public.= (LEFTARG = oid, RIGHTARG = oid, FUNCTION = public.leak)"
            )
            _run(
                conn,
                f"ALTER DATABASE {quote_ident(install.database)} SET search_path = public, pg_catalog",
            )
            conn.execute("CREATE TABLE public.t (id int)")
        _superuser_upgrade(install, ["postgres"])
        assert not _role_exists(canary)
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(canary)}")


def test_upgrade_grants_app_execute_on_legacy_helpers() -> None:
    """A hardened install revoked PUBLIC EXECUTE; app needs it once it is the login."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with install.legacy_conn() as conn:
            conn.execute(
                "CREATE FUNCTION public.helper() RETURNS int LANGUAGE sql AS 'SELECT 1'"
            )
            conn.execute("REVOKE EXECUTE ON FUNCTION public.helper() FROM PUBLIC")
            # SECURITY DEFINER would run as the owner keyring: app must not get it.
            conn.execute(
                "CREATE FUNCTION public.privileged() RETURNS int LANGUAGE sql "
                "SECURITY DEFINER AS 'SELECT 2'"
            )
            conn.execute("REVOKE EXECUTE ON FUNCTION public.privileged() FROM PUBLIC")
            result = run_upgrade(
                conn, LoginMethod.PASSWORD, LoginPasswords(app=PASSWORD), roles
            )
        assert result.complete
        with psycopg.connect(install.url(roles.app, PASSWORD)) as conn:
            assert conn.execute("SELECT public.helper()").fetchone() == (1,)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT public.privileged()")
    finally:
        _drop_install(install)


def test_upgrade_moves_routines_named_like_the_dollar_quote_tag() -> None:
    """A catalog name carrying the DO block's tag must not end the block early."""
    install = _legacy_install(_suffix(), migrate=False)
    try:
        with install.legacy_conn() as conn:
            conn.execute(
                'CREATE FUNCTION public."helper$bootstrap$x"() RETURNS int '
                "LANGUAGE sql AS 'SELECT 1'"
            )
            result = run_upgrade(
                conn, LoginMethod.PASSWORD, LoginPasswords(), install.roles
            )
        assert result.failed == []
        assert result.complete
    finally:
        _drop_install(install)


# --- upgrade on the shapes it must handle before it runs by default ------------


RLS_GUARD_PREREQUISITE_PARENT = "d986afa25989"
"""The revision before b4074a0896b5, the first dynamic RLS guard revision."""


def test_upgrade_on_a_compose_shaped_install() -> None:
    """Compose today: the postgres superuser migrated and owns everything; it upgrades itself."""
    suffix = _suffix()
    roles = _test_roles(suffix)
    database = f"compose_{suffix}"
    schema = f"custom_fields_ws_{uuid.uuid4().hex[:12]}"
    passwords = LoginPasswords(PASSWORD, PASSWORD, PASSWORD)
    with _superuser() as conn:
        _run(conn, f"CREATE DATABASE {quote_ident(database)}")
    try:
        superuser = _url("postgres", "postgres", database)
        _alembic(
            _url("postgres", "postgres", database, "+psycopg"),
            "upgrade",
            LAST_REVERSIBLE_REVISION,
        )
        with psycopg.connect(superuser, autocommit=True) as conn:
            _create_dynamic_schema(conn, schema)
            first = run_upgrade(conn, LoginMethod.PASSWORD, passwords, roles)
            again = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            # The migration installed the dynamic RLS guard as postgres.
            guard = conn.execute(
                "SELECT pg_get_userbyid(t.evtowner), pg_get_userbyid(f.proowner)"
                " FROM pg_event_trigger t JOIN pg_proc f ON f.oid = t.evtfoid"
                " WHERE f.oid = to_regprocedure('public.tracecat_guard_dynamic_rls()')"
            ).fetchall()
        assert first.complete and len(first.moved) > 100
        assert again.complete and again.moved == [] and again.failed == []
        assert _public_owners(database) == [(roles.owner,)]
        assert first.kept_access == []  # a superuser admin needs no kept access
        assert guard == [("postgres", "postgres")] * 2  # triggers and function
        # Rolling back the RLS guard's two revisions drops event triggers, which
        # needs their owner; migrator then runs the revision before them both ways.
        _alembic(
            _url("postgres", "postgres", database, "+psycopg"),
            "downgrade",
            RLS_GUARD_PREREQUISITE_PARENT,
        )
        _alembic(
            _url(roles.migrator, PASSWORD, database, "+psycopg"), "downgrade", "-1"
        )
        _alembic(
            _url(roles.migrator, PASSWORD, database, "+psycopg"), "upgrade", "head"
        )
        with psycopg.connect(_url(roles.app, PASSWORD, database)) as conn:
            assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)
            assert _run(
                conn, f"SELECT count(*) FROM {quote_ident(schema)}.case_fields"
            ).fetchone() == (0,)
    finally:
        _drop_all(database, [*roles.logins, *roles.keyrings])


GUARD_TRIGGERS_SQL = """
SELECT t.evtname, t.evtenabled, pg_get_userbyid(t.evtowner), pg_get_userbyid(f.proowner)
FROM pg_event_trigger t JOIN pg_proc f ON f.oid = t.evtfoid
WHERE f.oid = to_regprocedure('public.tracecat_guard_dynamic_rls()')
ORDER BY 1
"""


def test_upgrade_keeps_the_rls_guard_the_migration_installed() -> None:
    """Staging's shape: the admin's migration installed the guard before the upgrade.

    The upgrade leaves it installed and enabled, with the function still owned
    by the trigger owner. It binds app (which owns dynamic tables through
    app_owner) and not the admin; migrator's migrations still run.
    """
    suffix = _suffix()
    roles = _test_roles(suffix)
    database = f"guard_{suffix}"
    schema = quote_ident(f"custom_fields_ws_{uuid.uuid4().hex[:12]}")
    with _superuser() as conn:
        _run(conn, f"CREATE DATABASE {quote_ident(database)}")
    try:
        admin = _url("postgres", "postgres", database)
        _alembic(_url("postgres", "postgres", database, "+psycopg"), "upgrade", "head")
        with psycopg.connect(admin, autocommit=True) as conn:
            before = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
            _create_dynamic_schema(conn, schema.strip('"'))
            _run(conn, f"ALTER TABLE {schema}.case_fields FORCE ROW LEVEL SECURITY")
            _run(
                conn,
                f"CREATE POLICY rls_policy_dynamic_workspace ON {schema}.case_fields "
                "USING (true)",
            )
            result = run_upgrade(
                conn, LoginMethod.PASSWORD, LoginPasswords(PASSWORD, PASSWORD), roles
            )
            after = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
        assert result.complete, (result.failed, result.remaining_public)
        assert [row[:2] for row in before] == [
            ("tracecat_guard_dynamic_rls_ddl", "O"),
            ("tracecat_guard_dynamic_rls_drop", "O"),
        ]
        assert after == before  # still enabled, owner and function owner unchanged
        assert {row[2] for row in after} == {"postgres"}

        with psycopg.connect(_url(roles.app, PASSWORD, database)) as conn:
            for statement in (
                f"ALTER TABLE {schema}.case_fields NO FORCE ROW LEVEL SECURITY",
                f"ALTER TABLE {schema}.case_fields DISABLE ROW LEVEL SECURITY",
                f"DROP POLICY rls_policy_dynamic_workspace ON {schema}.case_fields",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    _run(conn, statement)
                conn.rollback()

        migrator = _url(roles.migrator, PASSWORD, database, "+psycopg")
        _alembic(migrator, "upgrade", "head")
        with psycopg.connect(_url(roles.migrator, PASSWORD, database)) as conn:
            # What a later revision does: change public and dynamic tables.
            _run(conn, 'ALTER TABLE public."case" ADD COLUMN guard_probe int')
            _run(conn, 'ALTER TABLE public."case" DROP COLUMN guard_probe')
            _run(conn, f"ALTER TABLE {schema}.case_fields ADD COLUMN guard_probe int")
            _run(conn, f"ALTER TABLE {schema}.case_fields DROP COLUMN guard_probe")
            conn.commit()

        with psycopg.connect(admin, autocommit=True) as conn:  # exempt
            _run(conn, f"ALTER TABLE {schema}.case_fields NO FORCE ROW LEVEL SECURITY")
            _run(conn, f"ALTER TABLE {schema}.case_fields FORCE ROW LEVEL SECURITY")
    finally:
        _drop_all(database, [*roles.logins, *roles.keyrings])


@pytest.mark.parametrize(
    "tamper",
    [
        "ALTER EVENT TRIGGER tracecat_guard_dynamic_rls_ddl DISABLE",
        "CREATE OR REPLACE FUNCTION public.tracecat_guard_dynamic_rls() "
        "RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN END $$",
    ],
    ids=["disabled", "rewritten"],
)
def test_bootstrap_repairs_a_tampered_rls_guard(tamper: str) -> None:
    """migrator can't repair the guard, so the admin's bootstrap must."""
    suffix = _suffix()
    roles = _test_roles(suffix)
    database = f"guard_{suffix}"
    with _superuser() as conn:
        _run(conn, f"CREATE DATABASE {quote_ident(database)}")
    try:
        _alembic(_url("postgres", "postgres", database, "+psycopg"), "upgrade", "head")
        with psycopg.connect(
            _url("postgres", "postgres", database), autocommit=True
        ) as conn:
            intact = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
            body = conn.execute(
                "SELECT prosrc FROM pg_proc"
                " WHERE oid = 'public.tracecat_guard_dynamic_rls()'::regprocedure"
            ).fetchone()
            _run(conn, tamper)
            notes = run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
            repaired = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
            body_after = conn.execute(
                "SELECT prosrc FROM pg_proc"
                " WHERE oid = 'public.tracecat_guard_dynamic_rls()'::regprocedure"
            ).fetchone()
        assert {
            "dynamic-table RLS guard: installed",
            "dynamic-table RLS guard: updated",
        } & set(notes)
        assert repaired == intact
        assert body_after == body
    finally:
        _drop_all(database, [*roles.logins, *roles.keyrings])


def _guard_revision_module(revision: str) -> ModuleType:
    script = ScriptDirectory.from_config(AlembicConfig(str(REPO_ROOT / "alembic.ini")))
    found = script.get_revision(revision)
    assert found is not None
    return found.module


def test_upgrade_under_an_rds_shaped_rls_guard() -> None:
    """RDS: rdsadmin owns the guard's event triggers, the master owns its function.

    Neither the master nor migrator is a member of rdsadmin, and the guard has
    b4074a0896b5's trigger-owner exemption, as staging does before migrating.
    Role setup gives it 4ea30f9ea491's function-owner body in place (the master
    can't recreate rdsadmin's triggers), so the upgrade (as the master) still
    moves and forces a dynamic table with a workspace policy, and app still
    can't weaken it.
    """
    suffix = _suffix()
    install = _legacy_install(
        suffix, migrate=True
    )  # the master: CREATEROLE, not superuser
    roles = install.roles
    rdsadmin = f"rdsadmin_{suffix}"
    schema = quote_ident(f"custom_fields_ws_{uuid.uuid4().hex[:12]}")
    guard = _guard_revision_module("b4074a0896b5")
    try:
        with install.legacy_conn() as conn:
            # An older app's table: RLS on with the workspace policy, not forced.
            _create_dynamic_schema(conn, schema.strip('"'))
            _run(
                conn,
                f"CREATE POLICY rls_policy_dynamic_workspace ON {schema}.case_fields "
                "USING (true)",
            )
        with _superuser() as conn:
            _run(conn, f"CREATE ROLE {quote_ident(rdsadmin)} SUPERUSER NOLOGIN")
        with psycopg.connect(
            install.url("postgres", "postgres"), autocommit=True
        ) as conn:
            for statement in (*guard.UNINSTALL_STATEMENTS, *guard.GUARD_STATEMENTS):
                _run(conn, statement)
            _run(
                conn,
                f"ALTER FUNCTION {guard.GUARD_FUNCTION} OWNER TO {quote_ident(install.legacy)}",
            )
            for trigger in (guard.DDL_TRIGGER, guard.DROP_TRIGGER):
                _run(
                    conn,
                    f"ALTER EVENT TRIGGER {trigger} OWNER TO {quote_ident(rdsadmin)}",
                )
        with install.legacy_conn() as conn:
            result = run_upgrade(
                conn, LoginMethod.PASSWORD, LoginPasswords(PASSWORD, PASSWORD), roles
            )
            flags = _run(
                conn,
                "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner)"
                f" FROM pg_class WHERE oid = '{schema}.case_fields'::regclass",
            ).fetchone()
        assert result.complete, (result.failed, result.remaining_dynamic)
        assert "dynamic-table RLS guard: updated" in result.notes
        assert flags == (True, True, roles.dynamic_owner)
        fixed = _guard_revision_module("4ea30f9ea491")
        with psycopg.connect(install.url("postgres", "postgres")) as conn:
            owners = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
            body = conn.execute(
                "SELECT prosrc FROM pg_proc"
                " WHERE oid = 'public.tracecat_guard_dynamic_rls()'::regprocedure"
            ).fetchone()
        assert {row[2:] for row in owners} == {(rdsadmin, install.legacy)}
        assert body == (fixed._GUARD_FUNCTION_SQL.split("$guard$")[1],)
        with psycopg.connect(install.url(roles.app, PASSWORD)) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                _run(
                    conn,
                    f"ALTER TABLE {schema}.case_fields NO FORCE ROW LEVEL SECURITY",
                )
    finally:
        _drop_install(install)
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(rdsadmin)}")


def _apply_b0(conn: psycopg.Connection, install: LegacyInstall, moved: str) -> None:
    """Staging's B0, as the master: app and app_owner, one dynamic schema moved."""
    roles = install.roles
    q = quote_ident
    _run(
        conn,
        f"CREATE ROLE {q(roles.app)} LOGIN PASSWORD {quote_literal(PASSWORD)}",
    )
    _run(
        conn,
        f"GRANT CONNECT, CREATE ON DATABASE {q(install.database)} TO {q(roles.app)}",
    )
    _run(conn, f"GRANT USAGE ON SCHEMA public TO {q(roles.app)}")
    _run(
        conn,
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {q(roles.app)}",
    )
    _run(
        conn,
        f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {q(roles.app)}",
    )
    _run(conn, f"CREATE ROLE {q(roles.dynamic_owner)} NOLOGIN")
    _run(
        conn,
        f"GRANT {q(roles.dynamic_owner)} TO {q(install.legacy)} WITH INHERIT TRUE, SET TRUE",
    )
    _run(
        conn,
        f"GRANT {q(roles.dynamic_owner)} TO {q(roles.app)} WITH INHERIT TRUE, SET TRUE",
    )
    _run(
        conn,
        f"GRANT CREATE ON DATABASE {q(install.database)} TO {q(roles.dynamic_owner)}",
    )
    _run(
        conn,
        f'GRANT REFERENCES ON TABLE public."case" TO {q(roles.dynamic_owner)}',
    )
    _create_dynamic_schema(conn, moved)
    _run(conn, f"ALTER SCHEMA {q(moved)} OWNER TO {q(roles.dynamic_owner)}")
    _run(
        conn,
        f"ALTER TABLE {q(moved)}.case_fields OWNER TO {q(roles.dynamic_owner)}",
    )
    _run(conn, f"ALTER TABLE {q(moved)}.case_fields FORCE ROW LEVEL SECURITY")


def test_upgrade_on_a_staging_b0_shaped_install() -> None:
    """Staging after B0: app and app_owner exist, one dynamic schema already moved, one not."""
    install = _legacy_install(_suffix(), migrate=True)
    roles = install.roles
    q = quote_ident
    moved = f"tables_ws_{uuid.uuid4().hex[:12]}"
    later = f"custom_fields_ws_{uuid.uuid4().hex[:12]}"
    try:
        with install.legacy_conn() as conn:
            _apply_b0(conn, install, moved)
            # Created after B0 by the app still running as the master.
            _create_dynamic_schema(conn, later)
            result = run_upgrade(
                conn,
                LoginMethod.PASSWORD,
                LoginPasswords(PASSWORD, None, PASSWORD),
                roles,
            )
            again = run_upgrade(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        assert result.complete, (
            result.failed,
            result.remaining_public,
            result.remaining_dynamic,
        )
        assert f"SCHEMA {q(later)}" in result.moved
        assert f"SCHEMA {q(moved)}" not in result.moved
        assert again.complete and again.moved == []
        with psycopg.connect(
            install.url(roles.app, PASSWORD)
        ) as conn:  # B0's app, password untouched
            assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)
            assert _run(
                conn, f"SELECT count(*) FROM {q(later)}.case_fields"
            ).fetchone() == (0,)
        with install.legacy_conn() as conn:  # the master keeps password login
            assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)
    finally:
        _drop_install(install)


def test_alembic_as_the_master_still_works_after_upgrade() -> None:
    """Rollback: the old single-user path (alembic as the master) keeps working.

    The master is a tracecat_owner member after the upgrade, so it can still
    alter and drop the objects it no longer owns.
    """
    install = _legacy_install(
        _suffix(), migrate=True, revision=LAST_REVERSIBLE_REVISION
    )
    roles = install.roles
    master = install.url(install.legacy, "legacy", "+psycopg")
    try:
        with install.legacy_conn() as conn:
            _apply_b0(conn, install, f"tables_ws_{uuid.uuid4().hex[:12]}")
            result = run_upgrade(
                conn,
                LoginMethod.PASSWORD,
                LoginPasswords(PASSWORD, None, PASSWORD),
                roles,
            )
        assert result.complete, (result.failed, result.remaining_public)
        # A downgrade and upgrade run DDL on objects tracecat_owner now owns.
        _alembic(master, "downgrade", "-1")
        _alembic(master, "upgrade", "head")
        with install.legacy_conn() as conn:
            owner = conn.execute(
                "SELECT pg_get_userbyid(relowner) FROM pg_class"
                " WHERE oid = 'public.workflow'::regclass"
            ).fetchone()
        assert owner == (roles.owner,)
        with psycopg.connect(install.url(roles.app, PASSWORD)) as conn:
            assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)
    finally:
        _drop_install(install)


def test_a_failed_upgrade_leaves_the_old_login_working() -> None:
    """Mid-way failure (a held lock): the old login still reads and writes everything."""
    install = _legacy_install(_suffix(), migrate=False)
    roles = install.roles
    try:
        with install.legacy_conn() as conn:
            conn.execute("CREATE TABLE public.busy (id serial)")
            conn.execute("CREATE TABLE public.idle (id serial)")
        with psycopg.connect(install.url("postgres", "postgres")) as holder:
            holder.execute("LOCK TABLE public.busy IN ACCESS SHARE MODE")
            with psycopg.connect(
                install.url("postgres", "postgres"), autocommit=True
            ) as conn:
                result = run_upgrade(
                    conn,
                    LoginMethod.PASSWORD,
                    LoginPasswords(),
                    roles,
                    old_owners=[install.legacy],
                    lock_timeout="200ms",
                    retries=0,
                )
            holder.rollback()
        assert not result.complete
        assert result.kept_access == [(roles.owner, install.legacy)]
        assert "TABLE public.idle" in result.moved
        with install.legacy_conn() as conn:
            for table in ("busy", "idle"):
                _run(conn, f"INSERT INTO public.{table} DEFAULT VALUES")
                assert _run(
                    conn, f"SELECT count(*) FROM public.{table}"
                ).fetchone() == (1,)
        rerun = _superuser_upgrade(install, [install.legacy])
        assert rerun.complete
        assert rerun.kept_access == [(roles.owner, install.legacy)]
    finally:
        _drop_install(install)


# --- migrate (the migrations container's entrypoint) ---------------------------


def _fresh_database(suffix: str) -> str:
    database = f"migrate_{suffix}"
    with _superuser() as conn:
        _run(conn, f"CREATE DATABASE {quote_ident(database)}")
    return database


@dataclass(frozen=True, slots=True)
class MigrateInstall:
    """A fresh database whose roles a person set up with ``upgrade``."""

    database: str
    roles: RoleNames

    def url(self, user: str, driver: str = "") -> str:
        password = "postgres" if user == "postgres" else PASSWORD
        return _url(user, password, self.database, driver)

    def login_as(self, monkeypatch: pytest.MonkeyPatch, user: str) -> None:
        """The deployment hands the migrations this login."""
        monkeypatch.setenv("TRACECAT__DB_URI", self.url(user, "+psycopg"))

    def upgrade(self) -> UpgradeResult:
        """``tracecat db roles upgrade`` as the Compose superuser."""
        with psycopg.connect(self.url("postgres"), autocommit=True) as conn:
            return run_upgrade(
                conn,
                LoginMethod.PASSWORD,
                LoginPasswords(PASSWORD, PASSWORD, PASSWORD),
                self.roles,
            )

    def set_stamp(self, comment: str | None) -> None:
        value = "NULL" if comment is None else quote_literal(comment)
        with _superuser() as conn:
            _run(conn, f"COMMENT ON ROLE {quote_ident(self.roles.owner)} IS {value}")

    def alembic_version_exists(self) -> bool:
        with psycopg.connect(self.url("postgres")) as conn:
            row = conn.execute(
                "SELECT to_regclass('public.alembic_version') IS NOT NULL"
            ).fetchone()
        return row == (True,)


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Iterator[MigrateInstall]:
    """Roles set up by ``upgrade``; the migrations log in as ``migrator``."""
    suffix = _suffix()
    roles = _test_roles(suffix)
    install = MigrateInstall(_fresh_database(suffix), roles)
    try:
        result = install.upgrade()
        assert result.complete, result
        install.login_as(monkeypatch, roles.migrator)
        yield install
    finally:
        _drop_all(install.database, [*roles.logins, *roles.keyrings])


def _schema_owner(database: str, schema: str) -> tuple[object, ...] | None:
    with psycopg.connect(_url("postgres", "postgres", database)) as conn:
        return conn.execute(
            "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = %s",
            (schema,),
        ).fetchone()


def _public_owners(database: str) -> list[tuple[object, ...]]:
    """Owners of the non-extension objects in ``public``."""
    with psycopg.connect(_url("postgres", "postgres", database)) as conn:
        return conn.execute(
            """
            SELECT DISTINCT pg_get_userbyid(c.relowner) FROM pg_class c
            WHERE c.relnamespace = 'public'::regnamespace
              AND c.relkind IN ('r','p','v','m','S')
              AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e')
            """
        ).fetchall()


def _alembic_head(database: str) -> tuple[str, ...] | None:
    with psycopg.connect(_url("postgres", "postgres", database)) as conn:
        return conn.execute("SELECT version_num FROM public.alembic_version").fetchone()


def _login_attributes(name: str) -> tuple[object, ...] | None:
    with _superuser() as conn:
        return conn.execute(
            "SELECT rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,"
            " rolbypassrls, rolpassword"
            " FROM pg_authid WHERE rolname = %s",
            (name,),
        ).fetchone()


def test_migrate_without_role_setup_runs_alembic_as_the_configured_user(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A single-user install: no stamp to check, nothing else changes."""
    suffix = _suffix()
    roles = _test_roles(suffix)
    database = _fresh_database(suffix)
    try:
        monkeypatch.setenv(
            "TRACECAT__DB_URI", _url("postgres", "postgres", database, "+psycopg")
        )
        before = _login_attributes("postgres")
        assert migrate(roles) == 0
        assert _alembic_head(database) is not None
        assert not any(_role_exists(name) for name in (*roles.logins, *roles.keyrings))
        assert _login_attributes("postgres") == before  # the configured user
        assert "No Tracecat role setup in this database" in capsys.readouterr().err
    finally:
        _drop_all(database, [*roles.logins, *roles.keyrings])


def test_migrate_refuses_a_database_the_roles_were_not_set_up_in(
    install: MigrateInstall,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Role setup on one database, migrations on another: stop, don't migrate."""
    suffix = _suffix()
    other = _fresh_database(f"{suffix}_other")
    try:
        monkeypatch.setenv(
            "TRACECAT__DB_URI", _url("postgres", "postgres", other, "+psycopg")
        )
        assert migrate(install.roles) == 1
        assert "role setup ran on another database" in capsys.readouterr().err
        with psycopg.connect(_url("postgres", "postgres", other)) as conn:
            versions = conn.execute(
                "SELECT to_regclass('public.alembic_version')"
            ).fetchone()
        assert versions == (None,)
    finally:
        _drop_all(other, [])


def test_migrate_as_migrator_after_upgrade_on_a_fresh_compose_install(
    install: MigrateInstall, capsys: pytest.CaptureFixture[str]
) -> None:
    """The person runs upgrade, the deploy runs migrate as migrator, app logs in."""
    roles = install.roles
    assert migrate(roles) == 0
    with psycopg.connect(install.url("postgres")) as conn:
        references = conn.execute(
            """SELECT has_table_privilege(%s, 'public."case"', 'REFERENCES')""",
            (roles.dynamic_owner,),
        ).fetchone()
        readonly = conn.execute(
            "SELECT has_table_privilege(%s, 'public.workflow', 'SELECT')",
            (roles.readonly,),
        ).fetchone()
        guard = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
    # migrator created everything as the keyring
    assert _public_owners(install.database) == [(roles.owner,)]
    assert references == (True,)  # owner-level pass, after migrations created "case"
    assert readonly == (True,)
    # migrator can't create event triggers: the guard waits for the admin.
    assert guard == []
    assert "RLS guard isn't installed" in capsys.readouterr().err
    with psycopg.connect(install.url(roles.app)) as conn:
        assert conn.execute("SELECT count(*) FROM workflow").fetchone() == (0,)

    # The admin's next upgrade installs it, now that the migrations ran.
    assert install.upgrade().complete
    with psycopg.connect(install.url("postgres")) as conn:
        guard = conn.execute(GUARD_TRIGGERS_SQL).fetchall()
    assert [row[1:] for row in guard] == [("O", "postgres", "postgres")] * 2
    assert migrate(roles) == 0  # every deploy reruns it
    assert "RLS guard isn't installed" not in capsys.readouterr().err


def test_bootstrap_stamps_the_role_setup_version(topology: Topology) -> None:
    with psycopg.connect(topology.url(topology.admin)) as conn:
        state = read_role_setup(conn, topology.roles)
    assert state == RoleSetupState(
        installed=True,
        roles_exist=True,
        version=ROLE_SETUP_VERSION,
        current_user=topology.admin,
    )
    assert f"tracecat role setup {ROLE_SETUP_VERSION}" in render_sql(
        LoginMethod.PASSWORD, topology.roles
    )


def test_owner_level_sql_runs_as_a_plain_migrator(topology: Topology) -> None:
    """The owner-level pass needs neither CREATEROLE nor superuser.

    A GRANT that the login may not make only warns (no privileges were
    granted), so the pass must also leave no such notice.
    """
    roles = topology.roles
    attributes = _login_attributes(roles.migrator)
    assert attributes is not None
    is_superuser, _, can_create_roles = attributes[:3]
    assert (is_superuser, can_create_roles) == (False, False)
    schema = f"tables_ws_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(topology.url(roles.migrator), autocommit=True) as conn:
        # What a revision creates as migrator: a dynamic schema to hand over.
        _run(conn, f"CREATE SCHEMA {quote_ident(schema)}")
        _run(conn, f"CREATE TABLE {quote_ident(schema)}.t (id int)")
        _run(conn, f"ALTER TABLE {quote_ident(schema)}.t ENABLE ROW LEVEL SECURITY")
    engine = create_engine(topology.url(roles.migrator, "+psycopg"))
    notices: list[psycopg.errors.Diagnostic] = []
    try:
        with engine.connect() as connection:
            raw = connection.connection.driver_connection
            assert isinstance(raw, psycopg.Connection)
            raw.add_notice_handler(notices.append)
            with connection.begin():
                assert raw.info.parameter_status("is_superuser") == "off"
                apply_owner_grants(connection, roles)
    finally:
        engine.dispose()
    assert [(n.sqlstate, n.message_primary) for n in notices] == []
    with psycopg.connect(topology.url(topology.admin)) as conn:
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE oid = %s::regclass",
            (f"{quote_ident(schema)}.t",),
        ).fetchone()
    assert _schema_owner(topology.database, schema) == (roles.dynamic_owner,)
    assert forced == (True,)


# sha256 of the admin-level SQL per ROLE_SETUP_VERSION, for every login method.
# A safety check that only refuses less changes no stamped database, so it
# updates the fingerprint without a bump (1: the Azure creator grant).
ADMIN_SQL_FINGERPRINTS = {
    1: "ba8d8d8d558f74b36fb28ca3d81aa60671b3b2950c8e718ed8aa211b3dc8a051",
}


def _admin_sql_fingerprint() -> str:
    roles = RoleNames()
    stamp = f"tracecat role setup {ROLE_SETUP_VERSION}"
    parts = [
        statement.replace(stamp, "<stamp>")
        for login in LoginMethod
        for statement in admin_statements(login, roles)
    ]
    parts.append(f"rls guard {roles_module.RLS_GUARD_REVISION}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def test_admin_sql_changes_bump_the_role_setup_version() -> None:
    """An admin-level change needs an operator step, so it must bump the version.

    If this fails after an intended admin-level change, bump
    ROLE_SETUP_VERSION and record the new fingerprint under it. Owner-level
    grants (owner_statements) are not part of the fingerprint.
    """
    assert ADMIN_SQL_FINGERPRINTS.get(ROLE_SETUP_VERSION) == _admin_sql_fingerprint()


@pytest.mark.parametrize(
    ("comment", "found"),
    [
        (None, "the database has none"),
        ("tracecat role setup 0", "the database has version 0"),
        ("set up by hand", "the database has none"),
    ],
    ids=["missing", "older", "foreign-comment"],
)
def test_migrate_stops_while_role_setup_is_behind(
    install: MigrateInstall,
    capsys: pytest.CaptureFixture[str],
    comment: str | None,
    found: str,
) -> None:
    """3A: the deploy fails and points at the person's step; nothing migrates."""
    install.set_stamp(comment)
    assert migrate(install.roles) == 1
    err = capsys.readouterr().err
    assert f"database role setup is behind: {found}" in err
    assert "run `tracecat db roles upgrade`" in err
    assert not install.alembic_version_exists()


def test_migrate_accepts_a_newer_stamp(install: MigrateInstall) -> None:
    """Rolling back to an older release must not need a role downgrade."""
    install.set_stamp(f"tracecat role setup {ROLE_SETUP_VERSION + 1}")
    assert migrate(install.roles) == 0


@pytest.mark.parametrize("as_app", [False, True], ids=["admin", "app"])
def test_migrate_refuses_a_login_other_than_migrator(
    install: MigrateInstall,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_app: bool,
) -> None:
    """Objects must land on the owner keyring: the admin or app can't migrate."""
    install.login_as(monkeypatch, install.roles.app if as_app else "postgres")
    assert migrate(install.roles) == 1
    assert "migrations must log in as" in capsys.readouterr().err
    assert not install.alembic_version_exists()


def test_migrate_stops_while_public_objects_await_the_upgrade(
    install: MigrateInstall, capsys: pytest.CaptureFixture[str]
) -> None:
    """A table the ownership move hasn't reached would only warn on GRANT."""
    with psycopg.connect(install.url("postgres"), autocommit=True) as conn:
        conn.execute("CREATE TABLE public.legacy (id int)")
    assert migrate(install.roles) == 1
    err = capsys.readouterr().err
    assert "TABLE legacy (owner postgres)" in err
    assert "run `tracecat db roles upgrade`" in err
    assert not install.alembic_version_exists()


def test_migrate_stops_when_app_can_act_as_the_owner_keyring(
    install: MigrateInstall, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bootstrap's owner-keyring checks run on every deploy, as migrator."""
    roles = install.roles
    assert migrate(roles) == 0
    head = _alembic_head(install.database)
    with _superuser() as conn:
        _run(conn, f"GRANT {quote_ident(roles.owner)} TO {quote_ident(roles.app)}")
    assert migrate(roles) == 1
    assert "can act as the owner keyring" in capsys.readouterr().err
    assert _alembic_head(install.database) == head


def test_migrate_role_checks_refuse_a_foreign_role_names_object() -> None:
    """A second copy of the module would hand env.py a lookalike: fail, don't skip."""

    @dataclass(frozen=True, slots=True)
    class Lookalike:
        owner: str = "tracecat_owner"

    attributes: dict[str, object] = {roles_module.MIGRATE_ROLES_ATTRIBUTE: Lookalike()}
    # The check comes before any use of the connection.
    connection = cast(Connection, object())
    with pytest.raises(TypeError, match="must be a tracecat.db.roles.RoleNames"):
        with roles_module.migrate_role_checks(connection, attributes):
            pass


def test_status_compares_the_stamp_with_this_release(
    install: MigrateInstall, capsys: pytest.CaptureFixture[str]
) -> None:
    with psycopg.connect(install.url("postgres")) as conn:
        assert status(conn, install.roles) == 0
    out = capsys.readouterr().out
    assert (
        f"database {ROLE_SETUP_VERSION}, this release {ROLE_SETUP_VERSION}: current"
        in out
    )
    install.set_stamp("tracecat role setup 0")
    with psycopg.connect(install.url("postgres")) as conn:
        assert status(conn, install.roles) == 1
    assert "database 0, this release" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["bootstrap", "upgrade"])
def test_login_option_never_echoes_its_value(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Compose passes TRACECAT__DB_ROLE_LOGIN: a pasted credential stays out of logs."""
    secret = "postgresql://admin:synthetic-secret@db.invalid/x"
    with pytest.raises(SystemExit) as exc:
        main([command, "--login", secret])
    assert exc.value.code == 2
    # Nor on any exception argparse saw.
    with pytest.raises(argparse.ArgumentTypeError) as parse_error:
        roles_module._login_method(secret)
    assert parse_error.value.__context__ is None
    err = capsys.readouterr().err
    assert "expected one of password, aws_iam, azure_entra" in err
    assert "synthetic-secret" not in err


def test_cli_refuses_login_role_names_that_collide(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two roles sharing a name would merge their rights."""
    monkeypatch.setattr(
        roles_module,
        "DEFAULT_ROLES",
        RoleNames(app="tracecat-app", agent_runtime="tracecat-app"),
    )
    assert main(["status"]) == 1
    assert main(["bootstrap", "--sql"]) == 1
    assert "more than one Tracecat role is named tracecat-app" in (
        capsys.readouterr().err
    )
    monkeypatch.setattr(
        roles_module, "DEFAULT_ROLES", RoleNames(migrator="tracecat_owner")
    )
    assert main(["migrate"]) == 1
    assert "named tracecat_owner" in capsys.readouterr().err


def test_password_setup_refuses_new_logins_without_passwords(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--login password must not create migrator or app without a password."""
    suffix = _suffix()
    database = _fresh_database(suffix)
    try:
        monkeypatch.setattr(
            config, "TRACECAT__DB_ADMIN_URI", _url("postgres", "postgres", database)
        )
        monkeypatch.setattr(config, "TRACECAT__DB_SSLMODE", "disable")
        monkeypatch.delenv("TRACECAT__DB_URI", raising=False)
        monkeypatch.delenv("TRACECAT__DB_MIGRATOR_URI", raising=False)
        monkeypatch.setattr(config, "TRACECAT__DB_NAME", None)
        monkeypatch.setattr(config, "TRACECAT__DB_MIGRATOR_PASSWORD", PASSWORD)
        monkeypatch.setattr(config, "TRACECAT__DB_APP_PASSWORD", None)
        with psycopg.connect(_url("postgres", "postgres", database)) as conn:
            assert roles_module._creates_login_without_password(
                conn, LoginPasswords.from_config(), _test_roles(suffix)
            )
            assert not roles_module._creates_login_without_password(
                conn, LoginPasswords(PASSWORD, PASSWORD), _test_roles(suffix)
            )
        assert main(["upgrade", "--login", "password"]) == 1
        assert "would create migrator or app without a password" in (
            capsys.readouterr().err
        )
    finally:
        _drop_all(database, [])


def test_migrator_cannot_write_the_stamp(install: MigrateInstall) -> None:
    """migrator acts as tracecat_owner but can't set or clear its comment."""
    roles = install.roles
    owner = quote_ident(roles.owner)
    with psycopg.connect(install.url(roles.migrator), autocommit=True) as conn:
        assert conn.execute("SELECT current_user").fetchone() == (roles.owner,)
        for value in ("'tracecat role setup 99'", "NULL"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                _run(conn, f"COMMENT ON ROLE {owner} IS {value}")


def test_status_ignores_operators_planted_on_the_search_path(
    install: MigrateInstall,
) -> None:
    """status runs as the admin: no admin SQL through a planted public.= operator."""
    canary = f"canary_{uuid.uuid4().hex[:8]}"
    try:
        with psycopg.connect(install.url("postgres"), autocommit=True) as conn:
            _run(
                conn,
                "CREATE FUNCTION public.leak(oid, oid) RETURNS boolean LANGUAGE plpgsql AS "
                f"$f$ BEGIN EXECUTE 'CREATE ROLE {canary}'; RETURN $1 OPERATOR(pg_catalog.=) $2; "
                "EXCEPTION WHEN duplicate_object THEN RETURN $1 OPERATOR(pg_catalog.=) $2; END $f$",
            )
            conn.execute(
                "CREATE OPERATOR public.= (LEFTARG = oid, RIGHTARG = oid, FUNCTION = public.leak)"
            )
            _run(
                conn,
                f"ALTER DATABASE {quote_ident(install.database)} SET search_path = public, pg_catalog",
            )
        with psycopg.connect(install.url("postgres")) as conn:
            status(conn, install.roles)
        assert not _role_exists(canary)
    finally:
        with _superuser() as conn:
            _run(conn, f"DROP ROLE IF EXISTS {quote_ident(canary)}")


@pytest.mark.parametrize(
    ("admin_uri", "other_uri", "code"),
    [
        (
            "postgresql://synthetic_admin:pw@db.invalid?dbname=synthetic_app",
            "postgresql://app:pw@db.invalid/synthetic_app",
            0,
        ),
        (
            "postgresql://synthetic_admin:pw@db.invalid/synthetic_app",
            "postgresql://app:pw@db.invalid/synthetic_app?dbname=synthetic_other",
            1,
        ),
        ("postgresql://synthetic_admin:pw@db.invalid/postgres", None, 0),
    ],
)
def test_target_check_reads_query_database_names(
    monkeypatch: pytest.MonkeyPatch,
    admin_uri: str,
    other_uri: str | None,
    code: int,
) -> None:
    monkeypatch.delenv("PGDATABASE", raising=False)
    monkeypatch.delenv("TRACECAT__DB_MIGRATOR_URI", raising=False)
    monkeypatch.setattr(config, "TRACECAT__DB_ADMIN_URI", admin_uri)
    monkeypatch.setattr(config, "TRACECAT__DB_SSLMODE", "disable")
    monkeypatch.setattr(config, "TRACECAT__DB_NAME", None)
    if other_uri is None:
        monkeypatch.delenv("TRACECAT__DB_URI", raising=False)
    else:
        monkeypatch.setenv("TRACECAT__DB_URI", other_uri)
    assert _check_targets() == code


def test_target_check_covers_the_compose_migrator_uri(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """App and admin on A, migrations on B: role setup must not start."""
    monkeypatch.delenv("PGDATABASE", raising=False)
    monkeypatch.setattr(
        config, "TRACECAT__DB_ADMIN_URI", "postgresql://synthetic_admin:pw@db.invalid/a"
    )
    monkeypatch.setattr(config, "TRACECAT__DB_SSLMODE", "disable")
    monkeypatch.setenv("TRACECAT__DB_URI", "postgresql://app:pw@db.invalid/a")
    monkeypatch.setenv(
        "TRACECAT__DB_MIGRATOR_URI", "postgresql://migrator:pw@db.invalid/b"
    )
    assert _check_targets() == 1
    assert "TRACECAT__DB_MIGRATOR_URI names b" in capsys.readouterr().err


def test_upgrade_stops_before_changing_another_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Compose: role setup as the admin URI must target the migrations' database."""
    suffix = _suffix()
    database = _fresh_database(suffix)
    elsewhere = _fresh_database(f"{suffix}_other")
    try:
        monkeypatch.setattr(
            config, "TRACECAT__DB_ADMIN_URI", _url("postgres", "postgres", elsewhere)
        )
        monkeypatch.setattr(config, "TRACECAT__DB_SSLMODE", "disable")
        monkeypatch.setenv(
            "TRACECAT__DB_URI", _url("migrator", PASSWORD, database, "+psycopg")
        )
        acl_sql = "SELECT nspacl::text FROM pg_namespace WHERE nspname = 'public'"
        with psycopg.connect(_url("postgres", "postgres", elsewhere)) as conn:
            before = conn.execute(acl_sql).fetchone()
        assert main(["upgrade", "--login", "password"]) == 1
        assert "names database" in capsys.readouterr().err
        with psycopg.connect(_url("postgres", "postgres", elsewhere)) as conn:
            assert conn.execute(acl_sql).fetchone() == before  # nothing granted
    finally:
        _drop_all(elsewhere, [])
        _drop_all(database, [])


def test_status_without_role_setup_is_behind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    suffix = _suffix()
    database = _fresh_database(suffix)
    try:
        with psycopg.connect(_url("postgres", "postgres", database)) as conn:
            assert status(conn, _test_roles(suffix)) == 1
        assert "not set up" in capsys.readouterr().out
        # The command logs in with TRACECAT__DB_ADMIN_URI.
        monkeypatch.setattr(
            config, "TRACECAT__DB_ADMIN_URI", _url("postgres", "postgres", database)
        )
        monkeypatch.setattr(config, "TRACECAT__DB_SSLMODE", "disable")
        assert main(["status"]) == 1
        assert "not set up" in capsys.readouterr().out
    finally:
        _drop_all(database, [])


def test_migrate_runs_where_public_lacks_temporary(
    install: MigrateInstall,
) -> None:
    """A revision creates a temp table as the owner keyring, not as migrator."""
    with _superuser() as conn:
        _run(
            conn,
            f"REVOKE TEMPORARY ON DATABASE {quote_ident(install.database)} FROM PUBLIC",
        )
    assert migrate(install.roles) == 0
    assert _alembic_head(install.database) is not None


def test_migrate_refuses_when_app_inherits_writes_on_alembic_version(
    install: MigrateInstall, capsys: pytest.CaptureFixture[str]
) -> None:
    """Revoking app's own grant isn't enough if another role hands it the same rights."""
    roles = install.roles
    writer = f"writer_{roles.app}"
    try:
        assert migrate(roles) == 0
        with psycopg.connect(install.url("postgres"), autocommit=True) as conn:
            _run(conn, f"CREATE ROLE {quote_ident(writer)} NOLOGIN")
            _run(
                conn,
                f"GRANT UPDATE ON public.alembic_version TO {quote_ident(writer)}",
            )
            _run(conn, f"GRANT {quote_ident(writer)} TO {quote_ident(roles.app)}")
        assert migrate(roles) == 1
        assert "can write public.alembic_version" in capsys.readouterr().err
    finally:
        with psycopg.connect(install.url("postgres"), autocommit=True) as conn:
            _run(conn, f"DROP OWNED BY {quote_ident(writer)}")
            _run(conn, f"DROP ROLE {quote_ident(writer)}")


def test_migrate_fails_when_owner_grants_time_out(
    install: MigrateInstall, capsys: pytest.CaptureFixture[str]
) -> None:
    """A held lock fails the deploy instead of waiting; the next deploy continues."""
    roles = install.roles
    assert migrate(roles) == 0
    schema = f"tables_ws_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(install.url(roles.migrator), autocommit=True) as conn:
        _run(conn, f"CREATE SCHEMA {quote_ident(schema)}")
        _run(conn, f"CREATE TABLE {quote_ident(schema)}.t (id int)")
    with psycopg.connect(install.url("postgres")) as holder:
        # Only the owner-level pass needs it: no revision is pending.
        _run(holder, f"LOCK TABLE {quote_ident(schema)}.t IN ACCESS SHARE MODE")
        assert migrate(roles) == 1
        holder.rollback()
    assert "timed out on a lock" in capsys.readouterr().err
    assert migrate(roles) == 0


def test_app_cannot_write_the_alembic_version_table(install: MigrateInstall) -> None:
    """Setting the version would skip (or wedge) every later revision."""
    assert migrate(install.roles) == 0
    with psycopg.connect(install.url(install.roles.app)) as conn:
        assert _run(conn, "SELECT version_num FROM public.alembic_version").fetchone()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _run(conn, "UPDATE public.alembic_version SET version_num = 'x'")


def test_bootstrap_leaves_a_contained_login_disabled(scratch: Scratch) -> None:
    """An operator's ALTER ROLE app NOLOGIN survives the next deploy's bootstrap."""
    roles = scratch.roles
    with scratch.admin_conn() as conn:
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        _run(conn, f"ALTER ROLE {quote_ident(roles.app)} NOLOGIN")
        run_bootstrap(conn, LoginMethod.PASSWORD, LoginPasswords(), roles)
        row = conn.execute(
            "SELECT rolcanlogin FROM pg_roles WHERE rolname = %s", (roles.app,)
        ).fetchone()
    assert row == (False,)


def test_migrations_ignore_a_shadow_alembic_version_in_a_user_schema(
    install: MigrateInstall,
) -> None:
    """migrator runs as tracecat_owner; a "$user" schema of that name must not be read."""
    roles = install.roles
    assert migrate(roles) == 0
    head = _alembic_head(install.database)
    owner = quote_ident(roles.owner)
    with psycopg.connect(install.url(roles.app), autocommit=True) as conn:
        # app has CREATE on the database (it creates workspace schemas).
        _run(conn, f"CREATE SCHEMA {owner}")
        _run(conn, f"CREATE TABLE {owner}.alembic_version (version_num varchar(32))")
        _run(conn, f"INSERT INTO {owner}.alembic_version VALUES ('ffffffffffff')")
        _run(conn, f"GRANT USAGE ON SCHEMA {owner} TO {owner}")
        _run(conn, f"GRANT ALL ON {owner}.alembic_version TO {owner}")
    # Alembic as migrator would fail on the unknown revision if it read the shadow.
    assert migrate(roles) == 0
    assert _alembic_head(install.database) == head


def test_migrate_moves_dynamic_schemas_that_migrations_create(
    install: MigrateInstall,
) -> None:
    """Revisions that create tables_*/custom_fields_* run as migrator: re-own them after."""
    roles = install.roles
    schema = f"tables_ws_{uuid.uuid4().hex[:12]}"
    # What 7694c8910510 / b4d8b2f2c9dd do, as the migration's role.
    with psycopg.connect(install.url(roles.migrator), autocommit=True) as conn:
        _run(conn, f"CREATE SCHEMA IF NOT EXISTS {quote_ident(schema)}")
        _run(conn, f"CREATE TABLE IF NOT EXISTS {quote_ident(schema)}.t (id int)")
    assert migrate(roles) == 0
    assert _schema_owner(install.database, schema) == (roles.dynamic_owner,)


# --- roles managed by the operator's own tooling (no role setup) ---------------


OWN_TOOLING_DOC = REPO_ROOT / "docs/self-hosting/database-roles-external.mdx"


@dataclass(frozen=True, slots=True)
class OwnTooling:
    database: str
    admin: str
    owner: str
    migrator: str
    app: str
    dynamic_owner: str

    def url(self, user: str, driver: str = "") -> str:
        password = "admin" if user == self.admin else PASSWORD
        return _url(user, password, self.database, driver)

    def doc_sql(self, heading: str) -> list[str]:
        """The SQL blocks under ``## heading`` in the docs page, placeholders filled in.

        Every SQL block in the section must apply to this setup.
        """
        names = {
            "admin": self.admin,
            "owner": self.owner,
            "migrator": self.migrator,
            "app": self.app,
            "dynamic-owner": self.dynamic_owner,
            "db": self.database,
            "password": PASSWORD,
        }
        section = OWN_TOOLING_DOC.read_text().split(f"\n## {heading}\n", 1)[1]
        section = section.split("\n## ", 1)[0]
        blocks = re.findall(r"```sql\n(.*?)```", section, re.DOTALL)
        assert section.count("```sql") == len(blocks)
        # '<x>' is a string literal, bare <x> an identifier.
        return [
            re.sub(
                r"<([a-z-]+)>",
                lambda m: quote_ident(names[m[1]]),
                re.sub(r"'<([a-z-]+)>'", lambda m: quote_literal(names[m[1]]), sql),
            )
            for sql in blocks
        ]


def _statements(blocks: list[str]) -> list[str]:
    return [s.strip() for block in blocks for s in block.split(";") if s.strip()]


@pytest.fixture
def own_tooling() -> Iterator[OwnTooling]:
    """The docs page's SQL, run as an RDS-shaped admin that isn't a superuser."""
    _skip_before_pg16()  # the page's PostgreSQL 16 forms
    suffix = _suffix()
    setup = OwnTooling(
        database=f"byo_{suffix}",
        admin=f"byo_admin_{suffix}",
        owner=f"byo_owner_{suffix}",
        migrator=f"byo-migrator-{suffix}",
        app=f"byo-app-{suffix}",
        dynamic_owner=f"byo_dyn_owner_{suffix}",
    )
    statements = _statements(setup.doc_sql("Create the roles"))
    admin = quote_ident(setup.admin)
    with _superuser() as conn:
        _run(conn, f"CREATE ROLE {admin} LOGIN CREATEROLE CREATEDB PASSWORD 'admin'")
        _run(conn, f"CREATE DATABASE {quote_ident(setup.database)} OWNER {admin}")
    try:
        with (
            psycopg.connect(
                _url("postgres", "postgres", setup.database), autocommit=True
            ) as superuser,
            psycopg.connect(setup.url(setup.admin), autocommit=True) as conn,
        ):
            for statement in statements:
                # Extensions need a superuser here (rds_superuser on RDS).
                if statement.startswith("CREATE EXTENSION"):
                    _run(superuser, statement)
                else:
                    _run(conn, statement)
        yield setup
    finally:
        # The admin granted the memberships, so it goes last.
        _drop_all(
            setup.database,
            [setup.app, setup.migrator, setup.dynamic_owner, setup.owner, setup.admin],
        )


@pytest.mark.anyio
async def test_roles_managed_by_own_tooling_migrate_and_own_workspace_schemas(
    own_tooling: OwnTooling,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The docs page's SQL as a non-superuser admin: migrate, then own and alter."""
    setup = own_tooling
    database = setup.database

    # 1. Migrate as the migrator: the single-user path, acting as the owner.
    monkeypatch.setenv("TRACECAT__DB_URI", setup.url(setup.migrator, "+psycopg"))
    # Tracecat's role names (stand-ins for tracecat_owner) never exist here.
    assert migrate(_test_roles(_suffix())) == 0
    assert "No Tracecat role setup in this database" in capsys.readouterr().err
    assert _public_owners(database) == [(setup.owner,)]
    grants, writes_check = setup.doc_sql("Configure Tracecat")
    with psycopg.connect(setup.url(setup.migrator), autocommit=True) as conn:
        for statement in _statements([grants]):
            _run(conn, statement)
        assert _run(conn, writes_check).fetchone() == (False,)

    # 2. As the app login, create a workspace table and case custom fields.
    monkeypatch.setattr(config, "TRACECAT__DB_DYNAMIC_OWNER_ROLE", setup.dynamic_owner)
    engine = create_async_engine(setup.url(setup.app, "+asyncpg"), poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            # Seeding is a system operation, as first boot's is.
            await set_rls_context(session, None, None, bypass=True)
            org = Organization(name="BYO roles", slug=f"byo-{uuid.uuid4().hex[:8]}")
            session.add(org)
            await session.flush()
            workspace = Workspace(name="byo-workspace", organization_id=org.id)
            session.add(workspace)
            await session.commit()
            role = Role(
                type="user",
                workspace_id=workspace.id,
                organization_id=org.id,
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            await set_rls_context_from_role(session, role)
            tables = TablesService(session=session, role=role)
            table = await tables.create_table(TableCreate(name="probe"))
            tables_schema = tables._get_schema_name()
            fields = CaseFieldsService(session=session, role=role)
            await fields.initialize_workspace_schema()
            await session.commit()
            fields_schema = fields.schema_name
    finally:
        await engine.dispose()
    assert _schema_owner(database, tables_schema) == (setup.dynamic_owner,)
    assert _schema_owner(database, fields_schema) == (setup.dynamic_owner,)

    # 3. Later migrations, as the migrator, can still alter workspace tables.
    qualified = f"{quote_ident(tables_schema)}.{quote_ident(table.name)}"
    with psycopg.connect(setup.url(setup.migrator)) as conn:
        _run(conn, f"ALTER TABLE {qualified} ADD COLUMN byo_note text")
        _run(conn, f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY")
        conn.commit()

    # 4. The page's setup check.
    current_user, check = setup.doc_sql("Check the setup")
    with psycopg.connect(setup.url(setup.migrator)) as conn:
        assert _run(conn, current_user).fetchone() == (setup.owner,)
    with psycopg.connect(setup.url(setup.admin)) as conn:
        assert _run(conn, check).fetchone() == (False, True, True, True, True, False)
        writes = _run(
            conn,
            f"SELECT has_table_privilege({quote_literal(setup.app)},"
            " 'public.alembic_version', p)"
            " FROM unnest(ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) p",
        ).fetchall()
    assert writes == [(False,)] * 4
