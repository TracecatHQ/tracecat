"""Exercise folding inbox:read into agent:read in PostgreSQL."""

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG


def test_inbox_read_holders_gain_agent_read() -> None:
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(
        "4c1d7a9e2b63"
    )
    assert revision is not None
    engine = create_engine(TEST_DB_CONFIG.sys_url_sync, poolclass=NullPool)
    try:
        with engine.begin() as connection:
            # Temporary tables isolate the scope contract from all other
            # application migrations and contain no user data.
            connection.execute(
                text(
                    """
                    CREATE TEMP TABLE scope (
                        id integer PRIMARY KEY,
                        name varchar(255),
                        description varchar(512),
                        organization_id integer
                    );
                    CREATE TEMP TABLE role_scope (
                        role_id integer,
                        scope_id integer,
                        PRIMARY KEY (role_id, scope_id)
                    );
                    INSERT INTO scope VALUES
                        (1, 'inbox:read', 'View inbox items', NULL),
                        (2, 'agent:read', 'View agents', NULL),
                        (3, 'inbox:*', NULL, 7),
                        (4, 'case:read', 'View cases', NULL),
                        (5, 'agent:read', 'Org copy', 7);
                    INSERT INTO role_scope VALUES
                        (10, 1),          -- inbox:read only
                        (11, 1), (11, 2), -- already has both
                        (12, 3),          -- wildcard over inbox
                        (13, 4);          -- unrelated
                    """
                )
            )
            with Operations.context(MigrationContext.configure(connection)):
                revision.module.upgrade()

                def links() -> list[tuple[int, int]]:
                    return [
                        (role_id, scope_id)
                        for role_id, scope_id in connection.execute(
                            text(
                                "SELECT role_id, scope_id FROM role_scope "
                                "ORDER BY role_id, scope_id"
                            )
                        )
                    ]

                migrated = [
                    (10, 1),
                    (10, 2),
                    (11, 1),
                    (11, 2),
                    (12, 2),
                    (12, 3),
                    (13, 4),
                ]
                assert links() == migrated
                assert (
                    connection.scalar(
                        text("SELECT description FROM scope WHERE id = 1")
                    )
                    == "Deprecated: use agent:read"
                )

                # Rerunning is a no-op, and downgrade keeps the grants.
                revision.module.upgrade()
                assert links() == migrated
                revision.module.downgrade()
                assert links() == migrated
                assert (
                    connection.scalar(
                        text("SELECT description FROM scope WHERE id = 1")
                    )
                    == "View inbox items"
                )
            connection.rollback()
    finally:
        engine.dispose()
