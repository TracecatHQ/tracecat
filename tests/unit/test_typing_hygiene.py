"""Unit tests for scripts/check_typing_hygiene.py."""

from __future__ import annotations

import subprocess
from pathlib import Path

import check_typing_hygiene as hygiene
import pytest

_PROD_PATH = Path("tracecat/example/service.py")
_TEST_PATH = Path("tests/unit/test_example.py")


def _rules(
    source: str,
    *,
    path: Path = _PROD_PATH,
    changed_lines: set[int] | None = None,
) -> list[tuple[int, str]]:
    return [
        (v.lineno, v.rule)
        for v in hygiene.check_source(path, source, changed_lines=changed_lines)
    ]


class TestBareIgnores:
    def test_rejects_bare_type_ty_and_pyright_ignores(self) -> None:
        source = (
            "x = 1  # type: ignore\n"
            "y = 2  # type: ignore[assignment]\n"
            "z = 3  # ty: ignore[invalid-assignment]\n"
            "w = 4  # pyright: ignore[reportAssignmentType]\n"
            "q = 5  # ty: ignore[invalid-assignment]  # noqa: E501\n"
            "r = 6  # ty: ignore[invalid-assignment] --   \n"
        )
        assert _rules(source) == [
            (1, "bare-ignore"),
            (2, "bare-ignore"),
            (3, "bare-ignore"),
            (4, "bare-ignore"),
            (5, "bare-ignore"),
            (6, "bare-ignore"),
        ]

    def test_accepts_inline_reason_or_double_dash(self) -> None:
        source = (
            "x = 1  # ty: ignore[invalid-assignment]  # reason: SQLAlchemy stub lacks overload\n"
            "y = 2  # type: ignore[arg-type] -- third-party stub mismatch\n"
            "z = 3  # type: ignore[valid-type]  # ty: ignore[invalid-type-form] -- dynamic Literal\n"
        )
        assert _rules(source) == []

    def test_ignores_string_literals_and_enforces_in_tests(self) -> None:
        source = (
            'pattern = "# type: ignore[assignment]"\n'
            "x = 1  # ty: ignore[invalid-assignment]\n"
        )
        assert _rules(source, path=_TEST_PATH) == [(2, "bare-ignore")]


class TestCastAndGetattr:
    def test_flags_unjustified_typing_cast_and_getattr(self) -> None:
        source = (
            "from typing import cast\n"
            "import typing as t\n"
            "a = cast(int, x)\n"
            "b = t.cast(str, y)\n"
            'c = getattr(obj, "attr")\n'
            "d = cast(int, z)  # noqa: E501\n"
        )
        assert _rules(source) == [
            (3, "unjustified-cast"),
            (4, "unjustified-cast"),
            (5, "unjustified-getattr"),
            (6, "unjustified-cast"),
        ]

    def test_accepts_inline_or_preceding_justification_comment(self) -> None:
        source = (
            "from typing import cast\n"
            "a = cast(int, x)  # narrowed by schema validation above\n"
            "# Dynamic SDK method dispatch from allowlist\n"
            "b = getattr(client, method_name)\n"
        )
        assert _rules(source) == []

    def test_shadowed_cast_import_and_parameter_are_not_flagged(self) -> None:
        source = (
            "import typing as t\n"
            "from typing import cast\n"
            "\n"
            "def query(column: object) -> object:\n"
            "    import sqlalchemy as t\n"
            "    return t.cast(column, t.String)\n"
            "\n"
            "def custom(cast: object, x: object) -> object:\n"
            "    return cast(int, x)\n"
        )
        assert _rules(source) == []

    def test_class_attribute_does_not_hide_module_cast_in_methods(self) -> None:
        source = (
            "from typing import cast\n"
            "\n"
            "class Query:\n"
            "    cast: int = 1\n"
            "\n"
            "    def value(self, x: object) -> int:\n"
            "        return cast(int, x)\n"
        )
        assert _rules(source) == [(7, "unjustified-cast")]

    def test_nested_class_and_match_pattern_capture_scoping(self) -> None:
        source = (
            "from typing import cast\n"
            "\n"
            "class Outer:\n"
            "    cast: int = 1\n"
            "\n"
            "    class Inner:\n"
            "        value: int = cast(int, 7)\n"
            "\n"
            "def custom(value: dict[str, object]) -> object:\n"
            "    match value:\n"
            '        case {"convert": cast}:\n'
            "            return cast(7)\n"
            "    return None\n"
        )
        assert _rules(source) == [(7, "unjustified-cast")]

    def test_branch_merged_typing_cast_alias_is_flagged(self) -> None:
        source = (
            "def convert(flag: bool, value: object) -> object:\n"
            "    if flag:\n"
            "        from typing import cast\n"
            "    else:\n"
            "        cast = lambda ty, val: val\n"
            "    return cast(int, value)\n"
        )
        assert _rules(source) == [(6, "unjustified-cast")]

    def test_ignores_sqlalchemy_cast_and_test_files(self) -> None:
        sa_source = (
            "import sqlalchemy as sa\n"
            "from sqlalchemy import cast\n"
            "expr1 = sa.cast(col, sa.String)\n"
            "expr2 = cast(col, sa.String)\n"
        )
        assert _rules(sa_source) == []

        test_source = (
            'from typing import cast\na = cast(int, x)\nb = getattr(obj, "x")\n'
        )
        assert _rules(test_source, path=_TEST_PATH) == []


class TestSqlalchemyMappings:
    def test_flags_mappings_and_respects_justified_escape_hatch(self) -> None:
        source = (
            "rows = result.mappings().all()\n"
            "ok = result.tuples().all()\n"
            "dyn = result.mappings().all()  # typing-hygiene: ignore[sqlalchemy-mappings] -- dynamic SQL\n"
        )
        assert _rules(source) == [(1, "sqlalchemy-mappings")]
        assert _rules(source, path=_TEST_PATH) == []


class TestErrorStringControlFlow:
    def test_flags_error_string_matching_in_conditionals(self) -> None:
        source = (
            "def f(err: str) -> int:\n"
            "    try:\n"
            "        work()\n"
            "    except Exception as problem:\n"
            '        if "not found" in str(problem).lower():\n'
            "            return 404\n"
            '        if str(problem).startswith("timeout"):\n'
            "            return 504\n"
            '    if "missing" in err:\n'
            "        return 400\n"
            '    if err.startswith("E_"):\n'
            "        return 422\n"
            '    return 1 if ("x" in err) else 0\n'
        )
        assert _rules(source) == [
            (5, "error-string-control-flow"),
            (7, "error-string-control-flow"),
            (9, "error-string-control-flow"),
            (11, "error-string-control-flow"),
            (13, "error-string-control-flow"),
        ]

    def test_flags_error_string_equality_and_ignores_structured_error_dicts(
        self,
    ) -> None:
        source = (
            "from typing import NotRequired, TypedDict\n"
            "\n"
            "class ErrorDict(TypedDict):\n"
            "    code: NotRequired[str]\n"
            "\n"
            "def structured(err: ErrorDict) -> str | None:\n"
            '    if "code" in err:\n'
            '        return err["code"]\n'
            "    return None\n"
            "\n"
            "def string_checks() -> int:\n"
            "    try:\n"
            "        work()\n"
            "    except Exception as exc:\n"
            '        if str(exc) == "timeout":\n'
            "            return 504\n"
            '        if str(exc) != "ok":\n'
            "            return 500\n"
            "        msg = str(exc)\n"
            '        if msg == "denied":\n'
            "            return 403\n"
            "    return 200\n"
        )
        assert _rules(source) == [
            (15, "error-string-control-flow"),
            (17, "error-string-control-flow"),
            (20, "error-string-control-flow"),
        ]

    def test_lexical_shadowing_for_error_string_vars(self) -> None:
        source = (
            "try:\n"
            '    raise ValueError("timeout")\n'
            "except Exception as exc:\n"
            "    msg = str(exc)\n"
            "\n"
            "def allowed(msg: str) -> bool:\n"
            '    return True if "admin" in msg else False\n'
            "\n"
            "err: dict[str, str] = {}\n"
            "\n"
            "def forbidden(err: str) -> bool:\n"
            '    return True if "timeout" in err else False\n'
        )
        assert _rules(source) == [(12, "error-string-control-flow")]

    def test_flags_exception_params_and_ignores_comprehension_and_for_targets(
        self,
    ) -> None:
        source = (
            "def status(exc: Exception) -> int:\n"
            '    if "timeout" in str(exc):\n'
            "        return 504\n"
            '    if str(exc).startswith("timeout"):\n'
            "        return 504\n"
            "    return 500\n"
            "\n"
            "def filter_dicts(values: list[dict[str, str]]) -> list[dict[str, str]]:\n"
            "    try:\n"
            '        raise ValueError("bad")\n'
            "    except Exception as exc:\n"
            "        err = str(exc)\n"
            "    out = []\n"
            "    for err in values:\n"
            '        if "code" in err:\n'
            "            out.append(err)\n"
            '    if any("code" in err for err in values):\n'
            "        pass\n"
            '    return [err for err in values if "code" in err]\n'
        )
        assert _rules(source) == [
            (2, "error-string-control-flow"),
            (4, "error-string-control-flow"),
        ]

    def test_api_error_typeddict_passes_and_conditional_generator_flags(self) -> None:
        source = (
            "from typing import TypedDict\n"
            "\n"
            "class APIError(TypedDict):\n"
            "    code: str\n"
            "\n"
            "def status(err: APIError) -> int:\n"
            '    if "code" in err:\n'
            "        return 400\n"
            "    return 500\n"
            "\n"
            "def check_attempts(attempts: list[int]) -> int:\n"
            "    try:\n"
            "        work()\n"
            "    except Exception as exc:\n"
            '        if any("timeout" in str(exc) for attempt in attempts):\n'
            "            return 504\n"
            "    return 200\n"
        )
        assert _rules(source) == [(15, "error-string-control-flow")]

    def test_imported_exceptions_and_branch_merged_error_provenance(self) -> None:
        source = (
            "import httpx\n"
            "from httpx import HTTPStatusError\n"
            "\n"
            "def status_direct(exc: HTTPStatusError) -> int:\n"
            '    if "timeout" in str(exc):\n'
            "        return 504\n"
            "    return 500\n"
            "\n"
            "def status_attr(exc: httpx.HTTPStatusError) -> int:\n"
            '    if "timeout" in str(exc):\n'
            "        return 504\n"
            "    return 500\n"
            "\n"
            "def status_branch(exc: Exception, retry: bool) -> int:\n"
            "    if retry:\n"
            "        msg = str(exc)\n"
            "    else:\n"
            '        msg = "ok"\n'
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
        )
        assert _rules(source) == [
            (5, "error-string-control-flow"),
            (10, "error-string-control-flow"),
            (19, "error-string-control-flow"),
        ]

    def test_terminated_branch_collection_membership_loops_and_walrus(self) -> None:
        source = (
            "def terminated_branch(exc: Exception, failed: bool) -> int:\n"
            "    if failed:\n"
            "        msg = str(exc)\n"
            "        return 500\n"
            "    else:\n"
            '        msg = "timeout setting"\n'
            '    if "timeout" in msg:\n'
            "        return 200\n"
            "    return 204\n"
            "\n"
            "def collection_membership(exc: Exception) -> int:\n"
            '    if str(exc) in {"timeout", "temporarily unavailable"}:\n'
            "        return 504\n"
            "    return 500\n"
            "\n"
            "def zero_iter_loop(exc: Exception, items: list[int]) -> int:\n"
            "    msg = str(exc)\n"
            "    for _item in items:\n"
            '        msg = "ok"\n'
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def walrus_check(exc: Exception) -> int:\n"
            '    if (msg := str(exc)) and "timeout" in msg:\n'
            "        return 504\n"
            "    return 500\n"
        )
        assert _rules(source) == [
            (12, "error-string-control-flow"),
            (20, "error-string-control-flow"),
            (25, "error-string-control-flow"),
        ]

    def test_loop_break_continue_else_finally_shortcircuit_walrus_and_mid_try(
        self,
    ) -> None:
        source = (
            "def loop_break(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    for _ in [1]:\n"
            "        msg = str(exc)\n"
            "        break\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def try_finally_return(exc: Exception, flag: bool) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        if flag:\n"
            "            msg = str(exc)\n"
            "            return 200\n"
            "    finally:\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "    return 200\n"
            "\n"
            "def short_circuit_walrus(exc: Exception, enabled: bool) -> int:\n"
            "    msg = str(exc)\n"
            '    enabled and (msg := "ok")\n'
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def loop_else_no_break(exc: Exception, items: list[int]) -> int:\n"
            "    msg = str(exc)\n"
            "    for _ in items:\n"
            "        pass\n"
            "    else:\n"
            '        msg = "timeout setting"\n'
            '    if "timeout" in msg:\n'
            "        return 200\n"
            "    return 204\n"
            "\n"
            "def direct_walrus_compare(exc: Exception) -> int:\n"
            '    if (msg := str(exc)) == "timeout":\n'
            "        return 504\n"
            '    if "timeout" in (msg2 := str(exc)):\n'
            "        return 504\n"
            "    return 500\n"
            "\n"
            "def mid_try_throw(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        msg = str(exc)\n"
            "        work()\n"
            '        msg = "ok"\n'
            "    except ValueError:\n"
            "        pass\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def bare_annotation_preserves_taint(exc: Exception) -> int:\n"
            "    msg = str(exc)\n"
            "    msg: str\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
        )
        assert _rules(source) == [
            (6, "error-string-control-flow"),
            (17, "error-string-control-flow"),
            (24, "error-string-control-flow"),
            (39, "error-string-control-flow"),
            (41, "error-string-control-flow"),
            (53, "error-string-control-flow"),
            (60, "error-string-control-flow"),
        ]

    def test_finally_loop_exits_pending_return_unmatched_throw_loop_carried_and_comp_boolop(
        self,
    ) -> None:
        source = (
            "def finally_taints_break(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    for _ in [1]:\n"
            "        try:\n"
            "            break\n"
            "        finally:\n"
            "            msg = str(exc)\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def finally_clears_break(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    for _ in [1]:\n"
            "        try:\n"
            "            msg = str(exc)\n"
            "            break\n"
            "        finally:\n"
            '            msg = "ok"\n'
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def finally_pending_return_no_normal_leak(exc: Exception, flag: bool) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        if flag:\n"
            "            msg = str(exc)\n"
            "            return 500\n"
            "    finally:\n"
            "        pass\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def unmatched_exception_reaches_finally(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        msg = str(exc)\n"
            "        work()\n"
            '        msg = "ok"\n'
            "    except KeyError:\n"
            '        msg = "ok"\n'
            "        return 400\n"
            "    finally:\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "    return 200\n"
            "\n"
            "def loop_carried_for_and_while(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    for _ in range(2):\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "        msg = str(exc)\n"
            '    other = "ok"\n'
            '    while "timeout" not in other:\n'
            "        other = str(exc)\n"
            "    return 200\n"
            "\n"
            "def comp_short_circuit_and_ifexp(exc: Exception, enabled: bool) -> int:\n"
            "    msg = str(exc)\n"
            "    if [i for i in [1] if (enabled and (msg := 'ok')) or 'timeout' in msg]:\n"
            "        return 504\n"
            "    msg2 = str(exc)\n"
            "    if [i for i in [1] if ((msg2 := 'ok') if enabled else True) and 'timeout' in msg2]:\n"
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def finally_taints_continue_next_iter(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    for _ in range(2):\n"
            "        try:\n"
            '            if "timeout" in msg:\n'
            "                return 504\n"
            "            continue\n"
            "        finally:\n"
            "            msg = str(exc)\n"
            "    return 200\n"
            "\n"
            "def catchall_base_exception_clears_finally(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        msg = str(exc)\n"
            '        raise ValueError("boom")\n'
            "    except BaseException:\n"
            '        msg = "ok"\n'
            "    finally:\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "    return 200\n"
        )
        assert _rules(source) == [
            (8, "error-string-control-flow"),
            (46, "error-string-control-flow"),
            (53, "error-string-control-flow"),
            (57, "error-string-control-flow"),
            (63, "error-string-control-flow"),
            (66, "error-string-control-flow"),
            (74, "error-string-control-flow"),
        ]

    def test_walrus_throw_trystar_aliased_base_exception_shift_register_match_guard_and_nested_loops(
        self,
    ) -> None:
        source = (
            "from builtins import BaseException as BE\n"
            "\n"
            "def walrus_in_throwing_call(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        work(msg := str(exc))\n"
            '        msg = "ok"\n'
            "    except ValueError:\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "    return 200\n"
            "\n"
            "def sequential_except_star(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    result = 200\n"
            "    try:\n"
            '        raise ExceptionGroup("g", [ValueError(), TypeError()])\n'
            "    except* ValueError:\n"
            "        msg = str(exc)\n"
            "    except* TypeError:\n"
            '        if "timeout" in msg:\n'
            "            result = 504\n"
            "    return result\n"
            "\n"
            "def aliased_catchall_clears_finally(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        msg = str(exc)\n"
            "        work()\n"
            '        msg = "ok"\n'
            "    except BE:\n"
            '        msg = "ok"\n'
            "    finally:\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "    return 200\n"
            "\n"
            "def seven_step_shift_register(exc: Exception) -> int:\n"
            "    m0 = str(exc)\n"
            '    m1 = m2 = m3 = m4 = m5 = m6 = "ok"\n'
            "    for _ in range(7):\n"
            '        if "timeout" in m6:\n'
            "            return 504\n"
            "        m6 = m5\n"
            "        m5 = m4\n"
            "        m4 = m3\n"
            "        m3 = m2\n"
            "        m2 = m1\n"
            "        m1 = m0\n"
            "    return 200\n"
            "\n"
            "def failed_match_guard_keeps_side_effect(exc: Exception, enabled: bool) -> int:\n"
            '    msg = "ok"\n'
            "    match 1:\n"
            "        case _ if (msg := str(exc)) and enabled:\n"
            "            return 500\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
        )
        assert _rules(source) == [
            (9, "error-string-control-flow"),
            (21, "error-string-control-flow"),
            (42, "error-string-control-flow"),
            (57, "error-string-control-flow"),
        ]

        # 16 deeply nested 2-iteration loops must converge linearly, not exponentially.
        lines = ["def deeply_nested(exc: Exception) -> int:"]
        for i in range(16):
            lines.append(f'    x{i} = "ok"')
        for i in range(16):
            indent = "    " * (i + 1)
            lines.append(f"{indent}for _ in range(2):")
            lines.append(f'{indent}    x{i} = "ok"')
        deep = "    " * 17
        lines.append(f"{deep}x15 = str(exc)")
        for i in range(15, -1, -1):
            indent = "    " * (i + 2)
            lines.append(f"{indent}x{i} = str(exc)")
        lines.append('    if "timeout" in x15:')
        lines.append("        return 504")
        lines.append("    return 200")
        nested_source = "\n".join(lines) + "\n"
        assert _rules(nested_source) == [(len(lines) - 2, "error-string-control-flow")]

    def test_mutated_catch_alias_raising_trystar_suppress_walrus_try_lazy_gen_and_nested_fns(
        self,
    ) -> None:
        source = (
            "from contextlib import suppress\n"
            "\n"
            "def mutated_catch_alias(exc: Exception) -> int:\n"
            "    Catch = KeyError\n"
            '    msg = "ok"\n'
            "    try:\n"
            "        msg = str(exc)\n"
            '        int("invalid")\n'
            '        msg = "ok"\n'
            "    except Catch:\n"
            '        msg = "ok"\n'
            "        Catch = BaseException\n"
            "    finally:\n"
            '        if "timeout" in msg:\n'
            "            return 504\n"
            "    return 200\n"
            "\n"
            "def raising_except_star_threads_state(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    result = 200\n"
            "    try:\n"
            "        try:\n"
            '            raise ExceptionGroup("g", [ValueError(), TypeError()])\n'
            "        except* ValueError:\n"
            "            msg = str(exc)\n"
            "            raise RuntimeError()\n"
            "        except* TypeError:\n"
            '            if "timeout" in msg:\n'
            "                result = 504\n"
            "    except RuntimeError:\n"
            "        pass\n"
            "    return result\n"
            "\n"
            "def contextlib_suppress_keeps_raised_provenance(exc: Exception, flag: bool) -> int:\n"
            '    msg = "ok"\n'
            "    with suppress(ValueError):\n"
            "        if flag:\n"
            "            msg = str(exc)\n"
            "            raise ValueError()\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
            "\n"
            "def bare_walrus_then_reset_in_try_is_clean(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    result = 200\n"
            "    try:\n"
            "        (msg := str(exc))\n"
            '        msg = "ok"\n'
            "    finally:\n"
            '        if "timeout" in msg:\n'
            "            result = 504\n"
            "    return result\n"
            "\n"
            "def unconsumed_generator_does_not_taint_but_consumed_does(exc: Exception) -> int:\n"
            '    msg = "ok"\n'
            "    gen = ((msg := str(exc)) for _ in [1])\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    list(gen)\n"
            '    if "timeout" in msg:\n'
            "        return 504\n"
            "    return 200\n"
        )
        assert _rules(source) == [
            (14, "error-string-control-flow"),
            (28, "error-string-control-flow"),
            (40, "error-string-control-flow"),
            (61, "error-string-control-flow"),
        ]

        # 14 nested functions inside loops must run linearly (not 2^14 visits).
        fn_lines: list[str] = []
        for i in range(14):
            indent = "    " * (i * 2)
            fn_lines.append(f"{indent}def f{i}(exc: Exception) -> int:")
            fn_lines.append(f'{indent}    msg{i} = "ok"')
            fn_lines.append(f"{indent}    for _ in range(2):")
        deep_indent = "    " * 28
        fn_lines.append(f'{deep_indent}if "timeout" in msg13:')
        fn_lines.append(f"{deep_indent}    return 504")
        for i in range(13, -1, -1):
            body_indent = "    " * (i * 2 + 2)
            ret_indent = "    " * (i * 2 + 1)
            fn_lines.append(f"{body_indent}msg{i} = str(exc)")
            fn_lines.append(f"{ret_indent}return 200")
        nested_fns = "\n".join(fn_lines) + "\n"
        assert _rules(nested_fns) == [(43, "error-string-control-flow")]

    def test_ignores_logging_and_non_error_conditionals_and_tests(self) -> None:
        source = (
            "def f(name: str) -> None:\n"
            "    try:\n"
            "        work()\n"
            "    except ValueError as e:\n"
            "        logger.warning(str(e))\n"
            '    if "admin" in name:\n'
            "        return\n"
        )
        assert _rules(source) == []
        assert _rules('if "x" in err:\n    pass\n', path=_TEST_PATH) == []


class TestPydanticPositionalDefaults:
    def test_flags_bare_and_positional_defaults_on_pydantic_models(self) -> None:
        source = (
            "from typing import ClassVar, Final\n"
            "from pydantic import BaseModel, ConfigDict, Field, PrivateAttr\n"
            "from tracecat.core.schemas import Schema\n"
            "\n"
            "class Parent(BaseModel):\n"
            "    model_config = ConfigDict(frozen=True)\n"
            "    TAG: ClassVar[str] = 'v1'\n"
            "    VERSION: Final[int] = 1\n"
            "    _cache: dict[str, int] = PrivateAttr(default_factory=dict)\n"
            "    required: str\n"
            "    good_default: str | None = Field(default=None)\n"
            "    good_factory: list[str] = Field(default_factory=list)\n"
            "    good_required_meta: str = Field(..., description='id')\n"
            "    bad_bare: int = 0\n"
            "    bad_positional: str = Field('abc', description='x')\n"
            "\n"
            "class Child(Parent):\n"
            "    also_bad: bool = False\n"
            "\n"
            "class CustomSchema(Schema):\n"
            "    bad_schema: str | None = None\n"
        )
        assert _rules(source) == [
            (14, "pydantic-positional-default"),
            (15, "pydantic-positional-default"),
            (18, "pydantic-positional-default"),
            (21, "pydantic-positional-default"),
        ]

    def test_handles_pydantic_aliases_and_annotated_positional_defaults(self) -> None:
        source = (
            "from typing import Annotated\n"
            "from pydantic import BaseModel as BM, Field as F\n"
            "\n"
            "class Item(BM):\n"
            "    good_alias: int = F(default=0)\n"
            "    good_annotated: Annotated[int, F(default=0)]\n"
            "    good_constraint: Annotated[int, F(ge=0)]\n"
            "    bad_bare: int = 0\n"
            "    bad_alias_pos: int = F(0)\n"
            "    bad_annotated_pos: Annotated[int, F(0)]\n"
        )
        assert _rules(source) == [
            (8, "pydantic-positional-default"),
            (9, "pydantic-positional-default"),
            (10, "pydantic-positional-default"),
        ]

    def test_handles_function_local_pydantic_and_cast_aliases(self) -> None:
        source = (
            "def factory_ok() -> object:\n"
            "    from pydantic import BaseModel, Field as F\n"
            "    class Item(BaseModel):\n"
            "        count: int = F(default=0)\n"
            "    return Item\n"
            "\n"
            "def factory_bad(x: object) -> object:\n"
            "    from pydantic import BaseModel as BM\n"
            "    from typing import cast as c\n"
            "    class Bad(BM):\n"
            "        count: int = 0\n"
            "    return c(int, x)\n"
        )
        assert _rules(source) == [
            (11, "pydantic-positional-default"),
            (12, "unjustified-cast"),
        ]

    def test_aliased_and_quoted_classvar_and_final_are_exempt(self) -> None:
        source = (
            "from typing import ClassVar, ClassVar as CV, Final as Fin\n"
            "from pydantic import BaseModel\n"
            "\n"
            "class Item(BaseModel):\n"
            '    TAG: CV[str] = "v1"\n'
            "    VERSION: Fin[int] = 1\n"
            '    QUOTED: "ClassVar[str]" = "v2"\n'
        )
        assert _rules(source) == []

    def test_imported_schema_base_and_class_local_field_alias(self) -> None:
        source = (
            "from pydantic import BaseModel\n"
            "from tracecat.artifacts.schemas import ArtifactSchema\n"
            "\n"
            "class BadSub(ArtifactSchema):\n"
            "    count: int = 0\n"
            "\n"
            "class LocalAlias(BaseModel):\n"
            "    from pydantic import Field as F\n"
            "    count: int = F(default=0)\n"
        )
        assert _rules(source) == [(5, "pydantic-positional-default")]

    def test_ignores_non_pydantic_classes_and_tests(self) -> None:
        source = (
            "from dataclasses import dataclass\n"
            "from enum import StrEnum\n"
            "from typing import TypedDict\n"
            "\n"
            "@dataclass\n"
            "class Item:\n"
            "    count: int = 0\n"
            "\n"
            "class Kind(StrEnum):\n"
            '    A = "a"\n'
            "\n"
            "class Payload(TypedDict):\n"
            "    x: int\n"
        )
        assert _rules(source) == []
        pydantic_in_test = (
            "from pydantic import BaseModel\nclass Dummy(BaseModel):\n    x: int = 1\n"
        )
        assert _rules(pydantic_in_test, path=_TEST_PATH) == []


class TestDiffScopingAndCli:
    def test_parse_unified_diff_extracts_added_lines(self) -> None:
        diff = (
            "diff --git a/tracecat/a.py b/tracecat/a.py\n"
            "--- a/tracecat/a.py\n"
            "+++ b/tracecat/a.py\n"
            "@@ -10,0 +11,3 @@\n"
            "+line11\n"
            "+line12\n"
            "+line13\n"
            "@@ -20,2 +23,0 @@\n"
            "-deleted1\n"
            "-deleted2\n"
            "@@ -30 +31 @@\n"
            "-old\n"
            "+new\n"
        )
        assert hygiene.parse_unified_diff(diff) == {
            Path("tracecat/a.py"): {11, 12, 13, 31}
        }

    def test_parse_unified_diff_unquotes_git_c_quoted_paths(self) -> None:
        diff = (
            'diff --git "a/tracecat/od\\"d.py" "b/tracecat/od\\"d.py"\n'
            '+++ "b/tracecat/od\\"d.py"\n'
            "@@ -0,0 +1,2 @@\n"
            "+x = 1\n"
            "+y = 2\n"
        )
        assert hygiene.parse_unified_diff(diff) == {Path('tracecat/od"d.py'): {1, 2}}

    def test_parse_unified_diff_ignores_plus_plus_lines_inside_hunk_body(self) -> None:
        diff = (
            "diff --git a/tracecat/real.py b/tracecat/real.py\n"
            "--- a/tracecat/real.py\n"
            "+++ b/tracecat/real.py\n"
            "@@ -2 +2 @@\n"
            "-old text\n"
            "+++ nonexistent.py\n"
            "@@ -10 +10 @@\n"
            "-    value = object()\n"
            '+    value = getattr(obj, "attr")\n'
        )
        assert hygiene.parse_unified_diff(diff) == {Path("tracecat/real.py"): {2, 10}}

    def test_parse_unified_diff_ignores_unicode_and_control_line_separators(
        self,
    ) -> None:
        diff = (
            "diff --git a/tracecat/real.py b/tracecat/real.py\n"
            "--- a/tracecat/real.py\n"
            "+++ b/tracecat/real.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            '+SENTINEL = "\u2028diff --git a/x.py b/x.py\u2028+++ b/x.py\f@@ -1,99 +1,99 @@"\n'
            "@@ -10 +10 @@\n"
            "-x = 1\n"
            '+x = getattr(obj, "attr")\n'
        )
        assert hygiene.parse_unified_diff(diff) == {Path("tracecat/real.py"): {1, 10}}

    def test_violation_format_escapes_control_characters(self) -> None:
        violation = hygiene.Violation(
            path=Path("tracecat/x\n::error::bad.py"),
            lineno=3,
            rule="bare-ignore",
            message="msg",
        )
        formatted = violation.format()
        assert "\n" not in formatted
        assert formatted.startswith("tracecat/x\\x0a::error::bad.py:3:")

    def test_changed_lines_scopes_out_untouched_legacy_violations(self) -> None:
        source = (
            "from pydantic import BaseModel\n"
            "class Legacy(BaseModel):\n"
            "    old_field: int = 0\n"
            "    new_field: int = 1\n"
        )
        assert _rules(source, changed_lines={4}) == [(4, "pydantic-positional-default")]
        assert _rules(source, changed_lines={1}) == []

    def test_rejects_diff_revspec_starting_with_dash(self) -> None:
        with pytest.raises(ValueError, match="Invalid git diff revision spec"):
            hygiene._changed_lines_from_diff("--output=/tmp/evil")

    def test_cli_staged_and_diff_modes_in_git_repo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def git(*args: str) -> None:
            subprocess.run(
                ["git", *args],
                cwd=tmp_path,
                check=True,
                capture_output=True,
                text=True,
            )

        git("init", "-b", "main")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        git("config", "commit.gpgsign", "false")

        target = tmp_path / "tracecat" / "mod.py"
        target.parent.mkdir(parents=True)
        target.write_text(
            "from pydantic import BaseModel\nclass M(BaseModel):\n    legacy: int = 0\n",
            encoding="utf-8",
        )
        git("add", ".")
        git("commit", "-m", "init")

        # Edit only a clean new line; untouched legacy line must not fail --staged.
        target.write_text(
            "from pydantic import BaseModel, Field\n"
            "class M(BaseModel):\n"
            "    legacy: int = 0\n"
            "    clean: int = Field(default=1)\n",
            encoding="utf-8",
        )
        git("add", str(target))
        monkeypatch.chdir(tmp_path)
        assert hygiene.main(["--files", "tracecat/mod.py", "--staged"]) == 0

        # Now stage a new violation on line 5; --staged must fail.
        target.write_text(
            "from pydantic import BaseModel, Field\n"
            "class M(BaseModel):\n"
            "    legacy: int = 0\n"
            "    clean: int = Field(default=1)\n"
            "    bad: str | None = None\n",
            encoding="utf-8",
        )
        git("add", str(target))
        assert hygiene.main(["--files", "tracecat/mod.py", "--staged"]) == 1

        git("commit", "-m", "add violation")
        assert hygiene.main(["--diff", "HEAD~1...HEAD"]) == 1
