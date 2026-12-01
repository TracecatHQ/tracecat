import ctypes
import os
import sys
from typing import Annotated, Any

import duckdb
from pydantic_core import to_jsonable_python
from typing_extensions import Doc

import tracecat_registry.integrations.aws_boto3 as aws_boto3
from tracecat_registry import SecretNotFoundError, registry, secrets
from tracecat_registry.config import TRACECAT__DUCKDB_EXTENSION_DIRECTORY
from tracecat_registry.integrations.amazon_s3 import s3_secret

try:
    import resource
except ImportError:  # Windows has no resource module; the direct backend runs there.
    resource = None

# Directory the Docker images preinstall DuckDB extensions into. Used as a
# fallback when TRACECAT__DUCKDB_EXTENSION_DIRECTORY is not set in the process
# environment — notably under nsjail executors, where the env var is not
# forwarded into the jail but this directory is bind-mounted (read-only) from
# the sandbox rootfs.
_DEFAULT_EXTENSION_DIRECTORY = "/usr/local/lib/duckdb/extensions"

# Address space budgeted per DuckDB thread when the process runs under an
# RLIMIT_AS cap (nsjail executors). DuckDB sizes its thread pool from the host
# CPU count, and each thread reserves address space for its allocator arena and
# read buffers, so a 16-thread pool exhausts a 2 GiB cap on multi-file S3 reads
# of a few hundred bytes each.
_ADDRESS_SPACE_PER_THREAD = 512 * 1024 * 1024

# DuckDB 2.0 starts an async I/O pool (``async_threads``, 4 x CPU count by
# default) at connect, alongside the worker pool. Under the sandbox's RLIMIT_NPROC (64 tasks
# by default) that leaves no room for the threads httpfs starts, so thread
# creation fails with "Resource temporarily unavailable". Size both pools from
# the task cap; the remainder covers httpfs threads and the Python process.
_TASKS_PER_ASYNC_THREAD = 16
_TASKS_PER_THREAD = 4
_DEFAULT_ASYNC_THREADS = 32

# Share of the sandbox memory budget (TRACECAT__SANDBOX_MEMORY_MB) DuckDB may
# use before spilling to disk. The jail hides its memory cgroup, so DuckDB would
# otherwise size itself from host RAM and be OOM-killed instead of spilling. The
# remainder covers the Python process and the rows converted for the result.
_SANDBOX_MEMORY_FRACTION = 0.7

_M_ARENA_MAX = -8
_MAX_MALLOC_ARENAS = 2


def _rows_to_json(
    columns: list[str], rows: list[tuple[Any, ...]]
) -> list[dict[str, Any]]:
    records = [dict(zip(columns, row)) for row in rows]
    return to_jsonable_python(records, fallback=str, exclude_none=False)


def _extension_directory() -> str | None:
    """Directory DuckDB should load extensions from, or None for its default.

    Prefer the configured ``TRACECAT__DUCKDB_EXTENSION_DIRECTORY``; otherwise fall
    back to the image's preinstalled directory when it exists. The fallback makes
    the pinned extensions usable across every executor backend — including nsjail
    sandboxes, where the env var is not forwarded into the jail but the directory
    is bind-mounted read-only from the rootfs. Returns None in local/dev where
    neither is present, so DuckDB keeps its default autoinstall behaviour.
    """
    if TRACECAT__DUCKDB_EXTENSION_DIRECTORY:
        return TRACECAT__DUCKDB_EXTENSION_DIRECTORY
    if os.path.isdir(_DEFAULT_EXTENSION_DIRECTORY):
        return _DEFAULT_EXTENSION_DIRECTORY
    return None


def _cap_malloc_arenas() -> None:
    if resource is None or not sys.platform.startswith("linux"):
        return
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_AS)
    if soft_limit == resource.RLIM_INFINITY:
        return

    # The httpfs signature-check threads each reserve a 64 MiB glibc malloc
    # arena, which can exhaust RLIMIT_AS long before process RSS reaches the cap.
    try:
        ctypes.CDLL(None).mallopt(_M_ARENA_MAX, _MAX_MALLOC_ARENAS)
    except (OSError, AttributeError):
        pass


def _out_of_memory_message(exc: duckdb.OutOfMemoryException) -> str:
    """Explain a DuckDB OOM so callers (often agents) narrow the query instead of retrying."""
    cap = ""
    if resource is not None:
        soft_limit, _ = resource.getrlimit(resource.RLIMIT_AS)
        if soft_limit != resource.RLIM_INFINITY:
            cap = f" (address-space cap {soft_limit // (1024 * 1024)} MiB)"
    detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    return (
        f"DuckDB ran out of memory in the action sandbox{cap}: {detail}. "
        "Running the same query again will fail the same way. Reduce the data "
        "the query reads: use a narrower glob, prefix, or date range, query "
        "fewer files at a time and combine the results, or select only the "
        "fields you need. JSON objects whose keys vary between rows use far "
        "more memory than objects with a fixed set of keys."
    )


def _thread_limit() -> int | None:
    """Thread count that fits the address-space and task caps, or None when uncapped.

    Queries can still lower or raise it with ``SET threads``.
    """
    if resource is None:
        return None
    caps: list[int] = []
    address_space, _ = resource.getrlimit(resource.RLIMIT_AS)
    if address_space != resource.RLIM_INFINITY:
        caps.append(max(1, address_space // _ADDRESS_SPACE_PER_THREAD))
    cpus = os.cpu_count() or 1
    tasks, _ = resource.getrlimit(resource.RLIMIT_NPROC)
    # A loose task cap (e.g. Docker's default ulimit) must not override DuckDB's
    # own cgroup-aware CPU detection.
    if (
        tasks != resource.RLIM_INFINITY
        and (by_tasks := tasks // _TASKS_PER_THREAD) < cpus
    ):
        caps.append(max(1, by_tasks))
    if not caps:
        return None
    return min(*caps, cpus)


def _async_thread_limit() -> int | None:
    """Async I/O thread count that fits the process task cap, or None when uncapped."""
    if resource is None:
        return None
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NPROC)
    if soft_limit == resource.RLIM_INFINITY:
        return None
    by_task_cap = max(1, soft_limit // _TASKS_PER_ASYNC_THREAD)
    return min(by_task_cap, _DEFAULT_ASYNC_THREADS)


def _memory_limit() -> str | None:
    """DuckDB memory limit within the sandbox memory budget, or None outside one."""
    try:
        budget_mb = int(os.environ.get("TRACECAT__SANDBOX_MEMORY_MB") or 0)
    except ValueError:
        return None
    if budget_mb <= 0:
        return None
    return f"{max(1, int(budget_mb * _SANDBOX_MEMORY_FRACTION))}MiB"


def _connect() -> duckdb.DuckDBPyConnection:
    """Open an in-process DuckDB connection.

    Loads extensions from the preinstalled directory (see ``_extension_directory``)
    instead of autoinstalling over the network when that directory is available.
    Caps the thread pool to the address-space and task limits (see ``_thread_limit``) and
    the async I/O pool to the task limit (see ``_async_thread_limit``). Inside a
    sandbox, limits memory to the sandbox budget (see ``_memory_limit``) so
    large queries spill to disk instead of being OOM-killed.
    """
    _cap_malloc_arenas()
    config: dict[str, str | bool | int | float | list[str]] = {}
    if extension_directory := _extension_directory():
        config["extension_directories"] = [extension_directory]
    if (threads := _thread_limit()) is not None:
        config["threads"] = threads
    if (async_threads := _async_thread_limit()) is not None:
        config["async_threads"] = async_threads
    if (memory_limit := _memory_limit()) is not None:
        config["memory_limit"] = memory_limit
    return duckdb.connect(config=config)


def _build_s3_secret(
    *,
    region_name: str | None = None,
    role_arn: str | None = None,
    role_session_name: str | None = None,
    external_id: str | None = None,
    duration_seconds: int | None = None,
) -> tuple[list[str], list[Any]] | None:
    """Build a parameterized S3 ``CREATE SECRET`` spec from the ``amazon_s3`` creds.

    Returns ``(options, params)`` for the secret, or ``None`` when no credentials
    are attached (the secret is optional). Credentials are resolved through the
    shared boto3 session so the full precedence applies, including cross-account
    ``AWS_ROLE_ARN`` AssumeRole (the temporary credentials carry a session token)
    and, when ``role_arn`` is given, a further chained AssumeRole.
    ``region_name`` overrides the secret's ``AWS_REGION`` as the S3 secret's region.

    Only fixed option names are placed in the statement text; every credential
    value is bound via a ``?`` parameter, so a secret value can never be parsed
    as SQL.
    """
    if not (
        secrets.get_or_default("AWS_ROLE_ARN")
        or secrets.get_or_default("AWS_ACCESS_KEY_ID")
    ):
        if role_arn:
            raise SecretNotFoundError(
                "role_arn requires AWS credentials in the amazon_s3 secret."
            )
        return None

    session = aws_boto3.get_sync_session(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    credentials = session.get_credentials()
    if credentials is None:
        raise ValueError("Resolved AWS session has no credentials.")
    frozen = credentials.get_frozen_credentials()
    if not frozen.access_key or not frozen.secret_key:
        raise ValueError("Resolved AWS session is missing access key credentials.")

    options = ["TYPE s3", "KEY_ID ?", "SECRET ?"]
    params: list[Any] = [frozen.access_key, frozen.secret_key]
    if frozen.token:
        options.append("SESSION_TOKEN ?")
        params.append(frozen.token)
    if session.region_name:
        options.append("REGION ?")
        params.append(session.region_name)
    return options, params


def _setup_s3_secret(
    con: duckdb.DuckDBPyConnection,
    *,
    region_name: str | None = None,
    role_arn: str | None = None,
    role_session_name: str | None = None,
    external_id: str | None = None,
    duration_seconds: int | None = None,
) -> None:
    """Create the S3 secret used for ``s3://`` reads, when credentials are attached.

    S3 access goes through httpfs, so it is loaded only when the ``amazon_s3``
    secret carries credentials. Plain queries (no credentials) load nothing and
    create nothing.
    """
    s3 = _build_s3_secret(
        region_name=region_name,
        role_arn=role_arn,
        role_session_name=role_session_name,
        external_id=external_id,
        duration_seconds=duration_seconds,
    )
    if s3 is None:
        return

    options, params = s3
    con.execute("LOAD httpfs")
    con.execute(f"CREATE OR REPLACE SECRET __tc_s3 ({', '.join(options)})", params)


@registry.register(
    default_title="Execute DuckDB SQL",
    description=("Execute SQL in an in-process DuckDB engine"),
    display_group="DuckDB",
    namespace="core.duckdb",
    secrets=[s3_secret],
)
def execute_sql(
    sql: Annotated[
        str,
        Doc("SQL to execute in an in-process DuckDB connection. "),
    ],
    region_name: Annotated[
        str | None,
        Doc(
            "AWS region of the S3 buckets this query reads. Overrides the AWS_REGION "
            "secret for the DuckDB S3 secret."
        ),
    ] = None,
    role_arn: aws_boto3.RoleArn = None,
    role_session_name: aws_boto3.RoleSessionName = None,
    external_id: aws_boto3.ExternalId = None,
    duration_seconds: aws_boto3.DurationSeconds = None,
) -> int | list[dict[str, Any]] | None:
    con = _connect()
    try:
        _setup_s3_secret(
            con,
            region_name=region_name,
            role_arn=role_arn,
            role_session_name=role_session_name,
            external_id=external_id,
            duration_seconds=duration_seconds,
        )
        con.execute(sql)
        if con.description is None:
            return con.rowcount
        columns = [column[0] for column in con.description]
        if not columns:
            return con.rowcount
        rows = con.fetchall()
        return _rows_to_json(columns, rows)
    except duckdb.OutOfMemoryException as exc:
        raise RuntimeError(_out_of_memory_message(exc)) from exc
    finally:
        con.close()
