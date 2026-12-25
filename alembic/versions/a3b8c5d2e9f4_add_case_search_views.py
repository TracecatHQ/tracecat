"""Add workspace-scoped case search views for indexed search under RLS.

Revision ID: a3b8c5d2e9f4
Revises: d7e2b9a4f1c8
Create Date: 2026-12-25 12:00:00.000000

Under PostgreSQL row-level security for a non-owner role, non-leakproof search
operators (``@@``, ``&&``, ``%>>``, ``LIKE``) cannot be pushed into GIN or
trigram ``Index Cond`` predicates on ``public."case"`` or
``public.case_search_word``.

This additive migration creates two read-only views owned by the table owner:
- ``public.case_search_source`` over ``public."case"``
- ``public.case_search_vocabulary`` over ``public.case_search_word``

Each view applies the exact same workspace isolation rule as the table's RLS
policy (from ``tracecat.db.tenant_rls``), strips write privileges added by
default privileges, and copies table-level ``SELECT`` grants from the
underlying table to every existing grantee without requiring superuser.
Downgrade drops both views without touching underlying tables or data.
"""

from collections.abc import Sequence

from alembic import op
from tracecat.db.tenant_rls import workspace_rls_view_session_subquery

# revision identifiers, used by Alembic.
revision: str = "a3b8c5d2e9f4"
down_revision: str | None = "d7e2b9a4f1c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SESSION_SUBQUERY = workspace_rls_view_session_subquery()

# Keep the CROSS JOIN of current_setting() values: a two-source view is not
# automatically updatable, so PostgreSQL refuses INSERT/UPDATE/DELETE even if
# write privileges are ever granted (defense in depth alongside REVOKE below).
# Do NOT set security_barrier or security_invoker:
# - security_barrier blocks pushing non-leakproof search operators (@@, &&,
#   %>>, LIKE) into GIN/trigram Index Cond, reintroducing full workspace scans.
# - security_invoker would run underlying table scans as the caller under RLS
#   instead of as the table owner, also blocking index pushdown.
_CREATE_CASE_SEARCH_SOURCE_SQL = f"""
CREATE OR REPLACE VIEW public.case_search_source AS
SELECT
    c.id,
    c.workspace_id,
    c.case_number,
    c.summary,
    c.description,
    c.summary_tsv,
    c.description_tsv,
    c.summary_words,
    c.description_words,
    c.summary_lexemes,
    c.description_lexemes,
    c.status
FROM public."case" AS c
CROSS JOIN (
    {_SESSION_SUBQUERY}
) AS s
WHERE s.bypass OR c.workspace_id = s.workspace_id
"""

# Same security and read-only guarantees as public.case_search_source above:
# CROSS JOIN blocks writes; no security_barrier and no security_invoker so
# pg_trgm %>> can use ix_case_search_word_word_trgm while the WHERE clause
# enforces the workspace RLS rule.
_CREATE_CASE_SEARCH_VOCABULARY_SQL = f"""
CREATE OR REPLACE VIEW public.case_search_vocabulary AS
SELECT
    w.id,
    w.workspace_id,
    w.word
FROM public.case_search_word AS w
CROSS JOIN (
    {_SESSION_SUBQUERY}
) AS s
WHERE s.bypass OR w.workspace_id = s.workspace_id
"""

_SYNC_OWNERSHIP_AND_GRANTS_SQL = """
DO $case_search_views$
DECLARE
    view_name text;
    source_name text;
    view_rel regclass;
    source_rel regclass;
    view_owner oid;
    source_owner oid;
    grantee_oid oid;
    grantee_name text;
    can_transfer boolean;
BEGIN
    FOR view_name, source_name IN
        VALUES
            ('case_search_source', 'case'),
            ('case_search_vocabulary', 'case_search_word')
    LOOP
        view_rel := pg_catalog.to_regclass(format('public.%I', view_name));
        source_rel := pg_catalog.to_regclass(format('public.%I', source_name));

        SELECT relowner INTO view_owner FROM pg_catalog.pg_class WHERE oid = view_rel;
        SELECT relowner INTO source_owner FROM pg_catalog.pg_class WHERE oid = source_rel;

        -- Keep each view owned by the owner of its underlying table so non-FORCE
        -- RLS is skipped for the view's scan while the view's WHERE clause
        -- enforces tenant isolation. Works without superuser when current_user
        -- can act as the table owner.
        IF view_owner <> source_owner THEN
            IF pg_catalog.current_setting('server_version_num')::int >= 160000 THEN
                can_transfer := (
                    pg_catalog.pg_has_role(current_user, source_owner, 'SET')
                    AND pg_catalog.pg_has_role(current_user, source_owner, 'USAGE')
                );
            ELSE
                can_transfer := pg_catalog.pg_has_role(current_user, source_owner, 'USAGE');
            END IF;
            IF can_transfer THEN
                EXECUTE format(
                    'ALTER VIEW public.%I OWNER TO %I',
                    view_name,
                    pg_catalog.pg_get_userbyid(source_owner)
                );
                view_owner := source_owner;
            END IF;
        END IF;

        -- Remove write/non-SELECT privileges that ALTER DEFAULT PRIVILEGES on
        -- TABLES may have added automatically when creating the view. The
        -- CROSS JOIN above is the second layer preventing writes.
        EXECUTE format(
            'REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON public.%I FROM PUBLIC',
            view_name
        );
        FOR grantee_name IN
            SELECT DISTINCT r.rolname
            FROM pg_catalog.pg_class AS v
            CROSS JOIN LATERAL pg_catalog.aclexplode(v.relacl) AS a
            JOIN pg_catalog.pg_roles AS r ON r.oid = a.grantee
            WHERE v.oid = view_rel
              AND a.grantee <> 0
              AND a.grantee <> view_owner
              AND a.privilege_type <> 'SELECT'
        LOOP
            EXECUTE format(
                'REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON public.%I FROM %I',
                view_name,
                grantee_name
            );
        END LOOP;

        -- Copy table-level SELECT grants from the underlying table to the view
        -- for every grantee (including PUBLIC and custom separate app logins)
        -- without requiring superuser.
        FOR grantee_oid, grantee_name IN
            SELECT DISTINCT
                a.grantee,
                CASE WHEN a.grantee = 0 THEN NULL ELSE r.rolname END
            FROM pg_catalog.pg_class AS src
            CROSS JOIN LATERAL pg_catalog.aclexplode(src.relacl) AS a
            LEFT JOIN pg_catalog.pg_roles AS r ON r.oid = a.grantee
            WHERE src.oid = source_rel
              AND a.privilege_type = 'SELECT'
              AND a.grantee <> view_owner
              AND (a.grantee = 0 OR r.rolname IS NOT NULL)
        LOOP
            IF grantee_oid = 0 THEN
                EXECUTE format('GRANT SELECT ON public.%I TO PUBLIC', view_name);
            ELSE
                EXECUTE format(
                    'GRANT SELECT ON public.%I TO %I',
                    view_name,
                    grantee_name
                );
            END IF;
        END LOOP;
    END LOOP;
END
$case_search_views$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_CREATE_CASE_SEARCH_SOURCE_SQL)
    op.execute(_CREATE_CASE_SEARCH_VOCABULARY_SQL)
    op.execute(_SYNC_OWNERSHIP_AND_GRANTS_SQL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP VIEW IF EXISTS public.case_search_vocabulary")
    op.execute("DROP VIEW IF EXISTS public.case_search_source")
