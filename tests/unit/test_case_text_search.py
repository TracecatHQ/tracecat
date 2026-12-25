"""Bounded query semantics, SQL composition, and plain-text excerpts."""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from tracecat import config
from tracecat.cases.text_search import (
    MAX_EXCERPT_LENGTH,
    build_case_text_expressions,
    case_search_excerpt,
    case_search_execution_context,
    get_case_search_excerpts,
    parse_case_text_query,
)
from tracecat.db.models import Case
from tracecat.query.errors import TracecatQueryTimeoutError
from tracecat.query.lexical_types import SearchMode

WORKSPACE = uuid.UUID("00000000-0000-4000-8000-000000000001")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  ",
        "x" * 1001,
        "bad\x00query",
        'powershell ""',
        '"unclosed',
        '"powershell"encoded',
        'powershell"encoded',
        "|",
        "word " * 33,
    ],
)
def test_rejects_malformed_or_excessive_shared_queries(value: str) -> None:
    with pytest.raises(ValueError):
        parse_case_text_query(value)


def test_punctuation_only_words_are_ignored_in_full_text() -> None:
    query = parse_case_text_query("powershell - encoded")
    assert [clause.value for clause in query.clauses] == ["powershell", "encoded"]
    with pytest.raises(ValueError, match="letter or number"):
        parse_case_text_query("-")


@pytest.mark.parametrize("value", ["CASE-0001", "case-1"])
def test_identifiers_match_exact_columns_and_indexed_text_mentions(value: str) -> None:
    expression = build_case_text_expressions(parse_case_text_query(value), WORKSPACE)
    statement = sa.select(Case.id).where(expression.predicate)
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "case_number =" in sql
    assert "LIKE" not in sql
    assert '"case".summary_tsv' in sql
    assert "tracecat_case_safe_vector_v1" not in sql
    assert "@@" in sql


def test_uuid_is_exact_and_large_case_numbers_are_rejected() -> None:
    query = parse_case_text_query("00000000-0000-4000-8000-000000000001")
    assert query.case_id is not None
    with pytest.raises(ValueError, match="Short ID number"):
        parse_case_text_query("CASE-9999999999")
    assert parse_case_text_query("1").case_number is None


def test_phrase_sql_uses_separate_source_vectors() -> None:
    expression = build_case_text_expressions(
        parse_case_text_query('"powershell encoded"'), WORKSPACE
    )
    sql = str(
        sa.select(Case.id)
        .where(expression.predicate)
        .compile(dialect=postgresql.dialect())
    )
    assert sql.count("phraseto_tsquery(") == 2
    assert '"case".summary_tsv @@ phraseto_tsquery(' in sql
    assert '"case".description_tsv @@ phraseto_tsquery(' in sql
    assert "pg_catalog.simple" in sql
    assert "||" not in sql
    assert "%>>" not in sql


def test_phrase_sql_skips_native_recheck_below_position_cap() -> None:
    from tracecat.cases.text_search import CASE_SEARCH_SOURCE

    for use_views, relation, table_sql in (
        (False, Case, '"case"'),
        (True, CASE_SEARCH_SOURCE, "case_search_source"),
    ):
        expression = build_case_text_expressions(
            parse_case_text_query('"powershell encoded"'),
            WORKSPACE,
            use_views=use_views,
        )
        id_col = CASE_SEARCH_SOURCE.c.id if use_views else Case.id
        sql = str(
            sa.select(id_col)
            .select_from(relation)
            .where(expression.predicate)
            .compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        for field in ("summary", "description"):
            assert (
                f"CASE WHEN ({table_sql}.{field}_tsv @@ phraseto_tsquery(" in sql
                and (
                    f"THEN true WHEN (NOT (EXISTS (SELECT 1 \nFROM unnest({table_sql}.{field}_tsv) AS w(lexeme, positions, weights) \nWHERE w.lexeme = ANY (tsvector_to_array(to_tsvector('pg_catalog.simple'::regconfig, 'powershell encoded'))) AND cardinality(w.positions) >= 255))) THEN false ELSE public.tracecat_case_text_matches_v1("
                )
                in sql
            )
        # Correlated EXISTS subqueries must not introduce a second FROM relation.
        assert sql.count(f"FROM {table_sql}") == 1


def test_fuzzy_operator_matches_index_expression_and_literals_are_bound() -> None:
    expression = build_case_text_expressions(
        parse_case_text_query("powershel"), WORKSPACE
    )
    sql = str(
        sa.select(Case.id)
        .where(expression.predicate)
        .compile(dialect=postgresql.dialect())
    )
    # psycopg doubles percent signs in compiled SQL, preserving the %>> operator.
    assert 'CAST("case".summary AS TEXT)' in sql
    assert "%%>>" in sql
    assert "EXISTS (SELECT" in sql
    assert "strict_word_similarity(" in sql
    # Typo words come from the workspace vocabulary, matched to stored lists.
    assert '"case".summary_words && array((SELECT case_search_word.word' in sql
    assert "case_search_word.workspace_id = %(workspace_id_1)s" in sql
    literal = build_case_text_expressions(
        parse_case_text_query("abc%_\\' OR true", mode=SearchMode.LITERAL), WORKSPACE
    )
    compiled = (
        sa.select(Case.id)
        .where(literal.predicate)
        .compile(dialect=postgresql.dialect())
    )
    assert "abc" not in str(compiled)
    assert "%abc\\%\\_\\\\' OR true%" in compiled.params.values()


def test_excerpt_is_plain_bounded_and_near_a_match() -> None:
    excerpt = case_search_excerpt(
        "description",
        "<p>"
        + "padding " * 800
        + "<b>NATIVE_STARTPowerShellNATIVE_STOP</b> &amp; alert</p>"
        + " tail" * 80,
        start_marker="NATIVE_START",
        stop_marker="NATIVE_STOP",
    )
    assert excerpt.field == "description"
    assert "PowerShell & alert" in excerpt.text
    assert "<b>" not in excerpt.text
    assert len(excerpt.text) <= MAX_EXCERPT_LENGTH
    assert excerpt.text.startswith("…")
    assert excerpt.text.endswith("…")


@pytest.mark.anyio
async def test_excerpt_batch_skips_empty_inputs_and_bounds_returned_ids() -> None:
    session = AsyncMock()
    query = parse_case_text_query("powershell")
    workspace = uuid.UUID("00000000-0000-4000-8000-000000000001")
    assert (
        await get_case_search_excerpts(
            session, workspace_id=workspace, case_ids=[], query=query
        )
        == {}
    )
    with pytest.raises(ValueError, match="one returned case page"):
        await get_case_search_excerpts(
            session, workspace_id=workspace, case_ids=[workspace] * 201, query=query
        )
    session.execute.assert_not_awaited()


def _settings_session(*, previous_planner: list[str]) -> AsyncMock:
    """A mock session whose statements return the given planner settings."""
    session = AsyncMock()
    session.execute.return_value = MagicMock(
        scalars=MagicMock(return_value=previous_planner)
    )
    return session


@pytest.mark.anyio
async def test_nonfuzzy_execution_keeps_timeout_without_trigram_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__CASE_SEARCH_STATEMENT_TIMEOUT_MS", 12_345)
    session = _settings_session(previous_planner=["on", "auto"])
    session.scalar.side_effect = ["0"]
    async with case_search_execution_context(session, use_trigram_threshold=False):
        pass
    assert [str(call.args[0]) for call in session.scalar.await_args_list] == [
        "SHOW statement_timeout",
    ]
    statements = [str(call.args[0]) for call in session.execute.await_args_list]
    assert statements[0] == "SET LOCAL statement_timeout = 12345"
    assert statements[1].startswith("SELECT current_setting(name)")
    assert all("set_config(name, value, true)" in sql for sql in statements[2:4])
    assert statements[4:] == ["SELECT set_config('statement_timeout', :timeout, true)"]
    assert not any("pg_trgm" in sql for sql in statements)


@pytest.mark.anyio
async def test_nested_fuzzy_execution_changes_and_restores_threshold_once() -> None:
    session = _settings_session(previous_planner=["on", "auto"])
    session.scalar.side_effect = ["0", "0.5", "1500ms", "0.65"]
    async with case_search_execution_context(session):
        async with case_search_execution_context(session):
            pass
    statements = [str(call.args[0]) for call in session.execute.await_args_list]
    assert statements.count("SELECT strict_word_similarity('', '')") == 2
    # Each context applies and restores the planner settings in one statement.
    assert sum("set_config(name, value, true)" in sql for sql in statements) == 4
    threshold_parameters = [
        call.args[1]
        for call in session.execute.await_args_list
        if "set_config('pg_trgm.strict_word_similarity_threshold'" in str(call.args[0])
    ]
    assert threshold_parameters == [{"threshold": "0.65"}, {"threshold": "0.5"}]


@pytest.mark.anyio
async def test_timeout_message_is_specific_to_case_search_and_retains_error_code() -> (
    None
):
    session = _settings_session(previous_planner=["on", "auto"])
    session.scalar.side_effect = ["0", "0.5"]
    with pytest.raises(
        TracecatQueryTimeoutError, match="Case search timed out"
    ) as error:
        async with case_search_execution_context(session):
            raise TracecatQueryTimeoutError()
    assert error.value.code.value == "query_timeout"
