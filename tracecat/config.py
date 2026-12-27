import base64
import binascii
import logging
import os
import re
import uuid
from enum import StrEnum
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from tracecat import __version__
from tracecat.agent.constants import (
    AGENT_SANDBOX_TIMEOUT_SECONDS_DEFAULT,
    AGENT_TIMEOUT_CLEANUP_BUFFER_SECONDS,
)
from tracecat.auth.enums import AuthType
from tracecat.db.iam.types import (
    TOKEN_SSLMODES,
    DbAuth,
    DbAuthMode,
    DbAwsIamAuth,
    DbAzureEntraAuth,
    DbPasswordAuth,
)
from tracecat.executor.enums import ExecutorBackendType
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.redis.types import (
    RedisAuth,
    RedisAuthMode,
    RedisAwsIamAuth,
    RedisAzureEntraAuth,
    RedisPasswordAuth,
)

# === Logger === #
logger = logging.getLogger(__name__)


def _coerce_env_numeric[T: int | float](*, var: str, value: str, default: T) -> T:
    if isinstance(default, int):
        try:
            return cast(T, int(value))
        except ValueError as e:
            raise ValueError(f"{var} must be an integer (got {value!r})") from e
    try:
        return cast(T, float(value))
    except ValueError as e:
        raise ValueError(f"{var} must be a float (got {value!r})") from e


def bound_env[T: int | float](
    var: str,
    default: T,
    *,
    lower: T | None = None,
    upper: T | None = None,
) -> T:
    """Read a numeric env var with default and optional clamped bounds."""
    if lower is not None and upper is not None and lower > upper:
        raise ValueError(
            f"Invalid bounds for {var}: lower ({lower}) cannot be greater than upper ({upper})"
        )

    env_value = os.environ.get(var)
    if env_value is None or env_value == "":
        bounded = default
    else:
        bounded = _coerce_env_numeric(var=var, value=env_value, default=default)

    if lower is not None and bounded < lower:
        bounded = lower
    if upper is not None and bounded > upper:
        bounded = upper
    return bounded


def env_bool(var: str, *, default: bool) -> bool:
    """Read a boolean env var with explicit tokens and code-defined defaults.

    Missing, empty, or whitespace-only values return default. Non-empty values
    must be one of 1, true, yes, on, 0, false, no, or off.

    Deployment files must not pass boolean env vars through as blank/defaultless
    values. Keep Compose entries as `${VAR:-default}` so `.env` overrides still
    work; keep `.env.example` entries explicit, never blank.
    `tests/unit/test_config.py` enforces this.
    """
    raw_value = os.environ.get(var)
    if raw_value is None or not raw_value.strip():
        return default

    value = raw_value.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False

    raise ValueError(f"{var} must be a boolean value (got {raw_value!r})")


class RLSMode(StrEnum):
    """Runtime mode for application-level RLS session behavior."""

    OFF = "off"
    SHADOW = "shadow"
    ENFORCE = "enforce"


class DBEncryptionAlgorithm(StrEnum):
    """Cipher used to encrypt new database values."""

    FERNET = "fernet"
    AES256GCM = "aes256gcm"


# === Internal Services === #
TRACECAT__APP_ENV: Literal["development", "staging", "production"] = cast(
    Literal["development", "staging", "production"],
    os.environ.get("TRACECAT__APP_ENV", "development"),
)
TRACECAT__SERVICE_NAME = os.environ.get("TRACECAT__SERVICE_NAME") or "tracecat"
"""Name of the Tracecat service running in this process.

Used to attribute database connections in `pg_stat_activity` via the PostgreSQL
`application_name` session setting.
"""

TRACECAT__API_URL = os.environ.get("TRACECAT__API_URL", "http://localhost:8000")
TRACECAT__API_ROOT_PATH = os.environ.get("TRACECAT__API_ROOT_PATH", "/api")
TRACECAT__API_DOCS_ENABLED = env_bool(
    "TRACECAT__API_DOCS_ENABLED",
    default=TRACECAT__APP_ENV == "development",
)
"""Serve interactive FastAPI docs UIs (/docs, /redoc) and build /openapi.json in-process.

Defaults to enabled in development and disabled in staging/production. When off,
/docs and /redoc return 404 and /openapi.json is served from the prebuilt file
at TRACECAT__API_OPENAPI_SPEC_PATH (falling back to in-process generation if
missing) so pods avoid permanent RSS overhead and event-loop stalls.
"""

TRACECAT__API_OPENAPI_SPEC_PATH = (
    os.environ.get("TRACECAT__API_OPENAPI_SPEC_PATH") or ""
).strip() or "/app/openapi.json"
"""Path to the prebuilt OpenAPI schema served at /openapi.json when API docs UIs are off."""
TRACECAT__PUBLIC_API_URL = os.environ.get(
    "TRACECAT__PUBLIC_API_URL", "http://localhost/api"
)
TRACECAT__PUBLIC_APP_URL = os.environ.get(
    "TRACECAT__PUBLIC_APP_URL", "http://localhost"
)

# Email (SMTP relay). Invitation email delivery is enabled only when every
# required value is configured.
TRACECAT__SMTP_HOST = (os.environ.get("TRACECAT__SMTP_HOST") or "").strip() or None
TRACECAT__SMTP_PORT = int(os.environ.get("TRACECAT__SMTP_PORT") or 587)
if not 1 <= TRACECAT__SMTP_PORT <= 65535:
    raise ValueError(f"TRACECAT__SMTP_PORT is an invalid port: {TRACECAT__SMTP_PORT}")
TRACECAT__SMTP_USER = (os.environ.get("TRACECAT__SMTP_USER") or "").strip() or None
# Whitespace is preserved: a stripped password is a different credential.
_smtp_password = os.environ.get("TRACECAT__SMTP_PASSWORD") or ""
TRACECAT__SMTP_PASSWORD = _smtp_password if _smtp_password.strip() else None
TRACECAT__EMAIL_FROM = (os.environ.get("TRACECAT__EMAIL_FROM") or "").strip() or None

TRACECAT__PLATFORM_OTEL_ENABLED = env_bool(
    "TRACECAT__PLATFORM_OTEL_ENABLED", default=False
)
"""Enable Tracecat-operated platform tracing, separate from agent OTel export."""

TRACECAT__LOOP_MAX_BATCH_SIZE = int(
    os.environ.get("TRACECAT__LOOP_MAX_BATCH_SIZE") or 64
)
"""Maximum number of parallel requests to the worker service."""

TRACECAT__DSL_SCHEDULER_MAX_PENDING_TASKS = int(
    os.environ.get("TRACECAT__DSL_SCHEDULER_MAX_PENDING_TASKS") or 64
)
"""Maximum number of scheduler task coroutines allowed in-flight."""

TRACECAT__CHILD_WORKFLOW_DISPATCH_WINDOW = bound_env(
    "TRACECAT__CHILD_WORKFLOW_DISPATCH_WINDOW",
    16,
    lower=8,
    upper=128,
)
"""Hard cap on concurrent child workflow dispatches for looped subflow execution."""

TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS = int(
    os.environ.get("TRACECAT__TIER_LIMITS_CACHE_TTL_SECONDS") or 30
)
"""TTL in seconds for cached per-organization effective tier limits."""

# === Admission overload detection (ENG-2619) === #
TRACECAT__ADMISSION_OVERLOAD_LOOP_LAG_SECONDS = bound_env(
    "TRACECAT__ADMISSION_OVERLOAD_LOOP_LAG_SECONDS",
    0.25,
    lower=0.01,
    upper=10.0,
)
"""Event-loop lag at or above which a Redis timeout in the admission gate counts as
executor overload, not a Redis outage: the work is deferred instead of run uncounted."""

# === Agent concurrency limits (ENG-2564) === #
TRACECAT__AGENT_TOOL_CALL_CAPACITY_WAIT_SECONDS = bound_env(
    "TRACECAT__AGENT_TOOL_CALL_CAPACITY_WAIT_SECONDS",
    5.0,
    lower=0.0,
    upper=60.0,
)
"""How long a live agent tool call waits for its organization's concurrent tool-call
limit before the model gets a retryable "capacity busy" tool error."""

TRACECAT__EXECUTOR_QUEUE = os.environ.get(
    "TRACECAT__EXECUTOR_QUEUE", "shared-action-queue"
)
"""Task queue for the ExecutorWorker (Temporal activity queue)."""

TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY = int(
    os.environ.get("TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY") or 4
)
"""Maximum concurrent iterations for a single executor-side action for_each loop."""

TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES = int(
    os.environ.get("TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES") or 16
)
"""Maximum concurrent activities for the ExecutorWorker Temporal worker."""

TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS = int(
    os.environ.get("TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS") or 16
)
"""Activity thread-pool size for the ExecutorWorker; bounds concurrent CPU-bound sync activities competing for the GIL."""

TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT = int(
    os.environ.get("TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT") or 60
)
"""Heartbeat timeout in seconds for executor activities.

If Temporal does not receive a heartbeat within this window, the activity
is considered failed and can be retried on a healthy worker. Set to 0 to disable."""

TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL = int(
    os.environ.get("TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL") or 30
)
"""Interval in seconds between heartbeat signals sent by executor activities.

Should be less than TRACECAT__ACTIVITY_HEARTBEAT_TIMEOUT (recommended: half)."""

TRACECAT__EXECUTOR_REGISTRY_CACHE_DIR = os.environ.get(
    "TRACECAT__EXECUTOR_REGISTRY_CACHE_DIR", "/tmp/tracecat/registry-cache"
)
"""Directory for caching extracted registry tarballs in subprocess mode. Uses /tmp for ephemeral storage."""

TRACECAT__EXECUTOR_REGISTRY_SQUASHFS_ENABLED = env_bool(
    "TRACECAT__EXECUTOR_REGISTRY_SQUASHFS_ENABLED", default=True
)
"""Prefer SquashFS registry artifacts when sidecars and mount support are available."""

TRACECAT__EXECUTOR_SQUASHFS_MOUNT_MAX_ATTEMPTS = bound_env(
    "TRACECAT__EXECUTOR_SQUASHFS_MOUNT_MAX_ATTEMPTS",
    3,
    lower=1,
)
"""Mount attempts per SquashFS artifact before falling back to extraction.

Losers of a node-wide loop-device race retry; raise this before raising
in-pod mount concurrency."""

TRACECAT__EXECUTOR_REGISTRY_DOWNLOAD_SLOTS = bound_env(
    "TRACECAT__EXECUTOR_REGISTRY_DOWNLOAD_SLOTS", 2, lower=1
)
"""Concurrent cold registry artifact downloads per executor process.

Each download reserves its bytes against the cache cap before writing."""

TRACECAT__EXECUTOR_REGISTRY_EXTRACT_SLOTS = bound_env(
    "TRACECAT__EXECUTOR_REGISTRY_EXTRACT_SLOTS", 1, lower=1
)
"""Concurrent registry artifact extractions per executor process.

unsquashfs already uses every visible core, so one is the default."""

TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_ENTRIES = int(
    os.environ.get("TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_ENTRIES") or 64
)
"""Maximum number of registry artifacts kept in the executor-local cache.

Set to 0 to disable entry-count eviction."""

TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_BYTES = int(
    os.environ.get("TRACECAT__EXECUTOR_REGISTRY_CACHE_MAX_BYTES") or 10 * 1024**3
)
"""Maximum on-disk size of the executor-local registry artifact cache, in bytes.

Cold downloads and extraction scratch are admitted within this bound. Mounted
artifacts only account for their backing image file. Set to 0 to disable
size-based eviction and materialization limits."""

TRACECAT__AGENT_SKILL_CACHE_DIR = os.environ.get(
    "TRACECAT__AGENT_SKILL_CACHE_DIR", "/tmp/tracecat/agent-skill-cache"
)
"""Directory for caching extracted published skills on executor workers."""

TRACECAT__COPILOT_SKILLS_DIR = (
    os.environ.get("TRACECAT__COPILOT_SKILLS_DIR") or "/var/lib/tracecat/copilot-skills"
)
"""Directory holding the built-in workspace-chat skills, assembled at image build
time from `content/copilot-skills` and the public `tracecat-plugins` repository.

Deliberately outside the Python package tree. These are markdown the agent reads,
not code that gets imported, and keeping them out of `packages/` means neither the
wheel build nor a development bind mount can serve a stale copy."""

TRACECAT__CONTENT_PACK_DIR = os.environ.get("TRACECAT__CONTENT_PACK_DIR") or str(
    Path(__file__).parents[1] / "content" / "builtin"
)
"""Directory holding the built-in content pack (manifest, skills, workflows).

Images copy `content/builtin` here and set the variable, because production
installs the package without the repository tree. Unset, it falls back to the
source checkout's `content/builtin` for local runs and tests. The fallback is
pure path arithmetic: this module is imported inside the Temporal workflow
sandbox, which rejects filesystem calls such as `Path.resolve()`."""

TRACECAT__AGENT_SKILL_CACHE_MAX_CONCURRENT_DOWNLOADS = int(
    os.environ.get("TRACECAT__AGENT_SKILL_CACHE_MAX_CONCURRENT_DOWNLOADS") or 8
)
"""Maximum concurrent file downloads while populating a cached published skill."""

# TODO: Set this as an environment variable
TRACECAT__SERVICE_ROLES_WHITELIST = [
    "tracecat-api",
    "tracecat-cli",
    "tracecat-llm-gateway",
    "tracecat-runner",
    "tracecat-schedule-runner",
    "tracecat-case-triggers",
    "tracecat-triggers",
    "tracecat-ui",
]
TRACECAT__DEFAULT_USER_ID = uuid.UUID(int=0)

# === DB Config === #
TRACECAT__DB_URI = os.environ.get(
    "TRACECAT__DB_URI",
    "postgresql+psycopg://postgres:postgres@postgres_db:5432/postgres",
)
TRACECAT__DB_NAME = os.environ.get("TRACECAT__DB_NAME")
"""The name of the database to connect to."""
TRACECAT__DB_USER = os.environ.get("TRACECAT__DB_USER")
"""The user to connect to the database with."""
TRACECAT__DB_PASS = os.environ.get("TRACECAT__DB_PASS")
"""The password to connect to the database with."""
TRACECAT__DB_ENDPOINT = os.environ.get("TRACECAT__DB_ENDPOINT")
"""The endpoint to connect to the database on."""
TRACECAT__DB_PORT = os.environ.get("TRACECAT__DB_PORT")
"""The port to connect to the database on."""
TRACECAT__DB_SSLMODE = os.environ.get("TRACECAT__DB_SSLMODE", "require")
"""The SSL mode to connect to the database with."""


def _parse_db_auth() -> DbAuth:
    raw_mode = (
        os.environ.get("TRACECAT__DB_AUTH_MODE") or ""
    ).strip().lower() or "password"
    # Don't echo the value, not even as the enum's chained error: a credential
    # pasted into the wrong variable would end up in the logs. So the error is
    # raised outside the except block.
    try:
        mode: DbAuthMode | None = DbAuthMode(raw_mode)
    except ValueError:
        mode = None
    match mode:
        case None:
            raise ValueError(
                f"TRACECAT__DB_AUTH_MODE must be one of {', '.join(DbAuthMode)}"
            )
        case DbAuthMode.PASSWORD:
            return DbPasswordAuth()
        case DbAuthMode.AZURE_ENTRA:
            client_id = os.environ.get("TRACECAT__DB_AZURE_CLIENT_ID", "").strip()
            return DbAzureEntraAuth(client_id=client_id or None)
        case DbAuthMode.AWS_IAM:
            host = (
                os.environ.get("TRACECAT__DB_AWS_IAM_HOST")
                or os.environ.get("TRACECAT__DB_ENDPOINT")
                or ""
            ).strip()
            raw_port = (
                os.environ.get("TRACECAT__DB_AWS_IAM_PORT")
                or os.environ.get("TRACECAT__DB_PORT")
                or "5432"
            ).strip()
            region = (
                os.environ.get("TRACECAT__DB_AWS_REGION")
                or os.environ.get("AWS_REGION")
                or os.environ.get("AWS_DEFAULT_REGION")
                or ""
            ).strip()
            missing = [
                name
                for name, value in (
                    ("TRACECAT__DB_AWS_IAM_HOST (or TRACECAT__DB_ENDPOINT)", host),
                    ("TRACECAT__DB_AWS_REGION", region),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    f"TRACECAT__DB_AUTH_MODE=aws_iam requires {', '.join(missing)}"
                )
            if not raw_port.isdigit():
                raise ValueError(
                    "TRACECAT__DB_AWS_IAM_PORT (or TRACECAT__DB_PORT) must be a "
                    "port number"
                )
            return DbAwsIamAuth(host=host, port=int(raw_port), region=region)


TRACECAT__DB_AUTH: DbAuth = _parse_db_auth()
"""How Tracecat logs in to Postgres, from ``TRACECAT__DB_AUTH_MODE`` (default
``password``).

- ``password``: ``DbPasswordAuth``; ``TRACECAT__DB_PASS``,
  ``TRACECAT__DB_PASS__ARN`` or ``TRACECAT__DB_URI``, as before.
- ``aws_iam``: ``DbAwsIamAuth``. Each new connection logs in as
  ``TRACECAT__DB_USER`` with an RDS IAM token signed for
  ``TRACECAT__DB_AWS_IAM_HOST`` / ``TRACECAT__DB_AWS_IAM_PORT`` (default: the
  connection's ``TRACECAT__DB_ENDPOINT`` / ``TRACECAT__DB_PORT``; set them to
  the RDS endpoint when connecting through a pooler that passes the token
  through) in ``TRACECAT__DB_AWS_REGION`` (default ``AWS_REGION``, then
  ``AWS_DEFAULT_REGION``).
- ``azure_entra``: ``DbAzureEntraAuth``. Each new connection logs in as
  ``TRACECAT__DB_USER`` (the identity's Postgres role name) with an Entra ID
  token for ``TRACECAT__DB_AZURE_CLIENT_ID`` (optional; DefaultAzureCredential
  reads ``AZURE_CLIENT_ID`` otherwise).

The token modes connect with ``TRACECAT__DB_USER``, ``TRACECAT__DB_ENDPOINT``,
``TRACECAT__DB_PORT`` and ``TRACECAT__DB_NAME`` (``TRACECAT__DB_URI`` is not
used, and must be unset), refuse a static password, and require ``TRACECAT__DB_SSLMODE`` of
``require`` or stricter.
"""

# Fail at startup: a token mode with a leftover password or a plaintext-capable
# sslmode is a misconfiguration, not something to fall back from.
if not isinstance(TRACECAT__DB_AUTH, DbPasswordAuth):
    if _db_missing := [
        name
        for name, value in (
            ("TRACECAT__DB_USER", TRACECAT__DB_USER),
            ("TRACECAT__DB_ENDPOINT", TRACECAT__DB_ENDPOINT),
            ("TRACECAT__DB_PORT", TRACECAT__DB_PORT),
            ("TRACECAT__DB_NAME", TRACECAT__DB_NAME),
        )
        if not value
    ]:
        raise ValueError(
            f"TRACECAT__DB_AUTH_MODE={TRACECAT__DB_AUTH.mode} requires "
            f"{', '.join(_db_missing)}"
        )
    if not ((_port := TRACECAT__DB_PORT or "").isdigit() and 0 < int(_port) < 65536):
        raise ValueError("TRACECAT__DB_PORT must be a port number")
    if TRACECAT__DB_PASS or os.environ.get("TRACECAT__DB_PASS__ARN"):
        raise ValueError(
            f"TRACECAT__DB_AUTH_MODE={TRACECAT__DB_AUTH.mode} logs in with a token: "
            "unset TRACECAT__DB_PASS and TRACECAT__DB_PASS__ARN"
        )
    # The token modes don't use TRACECAT__DB_URI, and alembic would log in with
    # it instead of a token, so it may not carry a credential (in the userinfo
    # or the query). Commands that run alembic with an explicit URI drop
    # TRACECAT__DB_AUTH_MODE from its environment.
    if os.environ.get("TRACECAT__DB_URI"):
        raise ValueError(
            f"TRACECAT__DB_AUTH_MODE={TRACECAT__DB_AUTH.mode} logs in with a token: "
            "unset TRACECAT__DB_URI"
        )
    if TRACECAT__DB_SSLMODE not in TOKEN_SSLMODES:
        raise ValueError(
            f"TRACECAT__DB_AUTH_MODE={TRACECAT__DB_AUTH.mode} requires TLS: set "
            f"TRACECAT__DB_SSLMODE to one of {', '.join(sorted(TOKEN_SSLMODES))}"
        )

TRACECAT__DB_ADMIN_URI = os.environ.get("TRACECAT__DB_ADMIN_URI") or None
"""Admin connection for ``tracecat db roles`` (``bootstrap``, ``upgrade``,
``status``) only.

A superuser or a ``CREATEROLE`` role such as the RDS master. Never give it to
app components. ``tracecat db roles migrate`` logs in as ``migrator`` and
doesn't read it (Compose's migrations service has it for its role setup step).
"""
TRACECAT__DB_MIGRATOR_PASSWORD = (
    os.environ.get("TRACECAT__DB_MIGRATOR_PASSWORD") or None
)
"""Password that ``tracecat.db.roles bootstrap --login password`` sets on ``migrator``."""
TRACECAT__DB_APP_PASSWORD = os.environ.get("TRACECAT__DB_APP_PASSWORD") or None
"""Password that ``tracecat.db.roles bootstrap --login password`` sets on ``app``."""
TRACECAT__DB_AGENT_RUNTIME_PASSWORD = (
    os.environ.get("TRACECAT__DB_AGENT_RUNTIME_PASSWORD") or None
)
"""Password that ``tracecat.db.roles bootstrap --login password`` sets on ``agent_runtime``."""

TRACECAT__DB_MIGRATOR_ROLE = (
    os.environ.get("TRACECAT__DB_MIGRATOR_ROLE") or ""
).strip() or "migrator"
"""Name of the migrations' login role in ``tracecat db roles``. Defaults to ``migrator``."""
TRACECAT__DB_APP_ROLE = (os.environ.get("TRACECAT__DB_APP_ROLE") or "").strip() or "app"
"""Name of the app components' login role in ``tracecat db roles``. Defaults to ``app``."""
TRACECAT__DB_AGENT_RUNTIME_ROLE = (
    os.environ.get("TRACECAT__DB_AGENT_RUNTIME_ROLE") or ""
).strip() or "agent_runtime"
"""Name of the agent runtime's login role in ``tracecat db roles``. Defaults to ``agent_runtime``."""

TRACECAT__DB_PASS__ARN = os.environ.get("TRACECAT__DB_PASS__ARN")
"""(AWS only) ARN of the secret to connect to the database with."""

TRACECAT__DB_DYNAMIC_OWNER_ROLE = (
    os.environ.get("TRACECAT__DB_DYNAMIC_OWNER_ROLE") or ""
).strip() or "app_owner"
"""Role that owns new dynamic schemas and tables (``tables_*``, ``custom_fields_*``).

Defaults to ``app_owner``, the topology's dynamic keyring. Objects are handed
over only when the role exists and the connecting role can act as it
(``tracecat.db.roles bootstrap`` grants ``app_owner`` to ``app`` with INHERIT
and SET); otherwise the connecting role keeps ownership, as before role setup.
"""

TRACECAT__DB_MAX_OVERFLOW = int(os.environ.get("TRACECAT__DB_MAX_OVERFLOW") or 60)
"""The maximum number of connections to allow in the pool."""
TRACECAT__DB_POOL_SIZE = int(os.environ.get("TRACECAT__DB_POOL_SIZE") or 10)
"""The size of the connection pool."""
TRACECAT__DB_POOL_TIMEOUT = int(os.environ.get("TRACECAT__DB_POOL_TIMEOUT") or 30)
"""The timeout for the connection pool."""
TRACECAT__DB_POOL_RECYCLE = int(os.environ.get("TRACECAT__DB_POOL_RECYCLE") or 600)
"""The time to recycle the connection pool."""
TRACECAT__DB_AUTH_POOL_SIZE = int(os.environ.get("TRACECAT__DB_AUTH_POOL_SIZE") or 5)
"""The size of the dedicated connection pool for short authentication lookups.

This pool is an operational bulkhead, not a database privilege boundary. It
uses the same database role and URI as the main pool.
"""
TRACECAT__DB_AUTH_MAX_OVERFLOW = int(
    os.environ.get("TRACECAT__DB_AUTH_MAX_OVERFLOW") or 5
)
"""The maximum number of overflow connections for the authentication pool."""

# === Per-org DB session gate === #
TRACECAT__DB_ORG_SESSION_CAP = (
    int(cap) if (cap := os.environ.get("TRACECAT__DB_ORG_SESSION_CAP")) else None
)
"""Concurrent action gateway operations one organization may run per process.

Unset (the default) means no limit. A unit is one gateway operation. Leave
headroom for other orgs:

    cap x peak executor processes (including surge and draining)
        x connections per operation <= PgDog backends - headroom

Every gateway route runs on its request session, so an operation usually holds
1 connection. Some hold more for a short time:

- 2: table semantic search opens its own sessions one at a time; a cold
  per-process cache (audit settings, start-rate limits) reads on its own
  session; case batch updates and failed audited operations write their audit
  events on their own session, so an audit error cannot abort the operation's
  transaction; case comment agent dispatch runs after commit on its own session.
- 3: one of those own-session audit events while the audit-settings cache is
  cold (30 s TTL per org), because the cache read opens a session inside it.

Sessions outside the gateway are not counted. Regions differ: EU is tightest
(PgDog 2 x 60 = 120 backends).
"""
if TRACECAT__DB_ORG_SESSION_CAP is not None and TRACECAT__DB_ORG_SESSION_CAP < 1:
    raise ValueError(
        "TRACECAT__DB_ORG_SESSION_CAP must be at least 1 "
        f"(got {TRACECAT__DB_ORG_SESSION_CAP}); unset it for no limit"
    )


# === Auth config === #
# Infrastructure config
def _parse_auth_types() -> set[AuthType]:
    auth_types: set[AuthType] = set()
    raw_auth_types = os.environ.get("TRACECAT__AUTH_TYPES", "").strip()
    if not raw_auth_types:
        return {AuthType.BASIC}

    for auth_type in raw_auth_types.split(","):
        if not (t := auth_type.strip().lower()):
            continue
        if t == "google_oauth":
            logger.warning(
                "Ignoring removed auth type 'google_oauth' in TRACECAT__AUTH_TYPES; use 'oidc' instead."
            )
            continue
        try:
            auth_types.add(AuthType(t))
        except ValueError:
            logger.warning("Invalid auth type %r in TRACECAT__AUTH_TYPES, skipping", t)

    if not auth_types:
        raise ValueError(
            "TRACECAT__AUTH_TYPES must include at least one supported auth type"
        )
    return auth_types


TRACECAT__AUTH_TYPES = _parse_auth_types()
"""The set of allowed auth types on the platform. If an auth type is not in this set,
it cannot be enabled."""

TRACECAT__AUTH_REQUIRE_EMAIL_VERIFICATION = env_bool(
    "TRACECAT__AUTH_REQUIRE_EMAIL_VERIFICATION", default=False
)
SESSION_EXPIRE_TIME_SECONDS = int(
    os.environ.get("SESSION_EXPIRE_TIME_SECONDS") or 86400 * 7
)  # 7 days
SESSION_LAST_SEEN_UPDATE_INTERVAL_SECONDS = int(
    os.environ.get("SESSION_LAST_SEEN_UPDATE_INTERVAL_SECONDS") or 300
)
"""Minimum interval between ``last_seen_at`` writes for an active session."""
CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS = int(
    os.environ.get("CREDENTIAL_LAST_USED_UPDATE_INTERVAL_SECONDS") or 60
)
"""Minimum interval between ``last_used_at`` writes for API keys, webhooks, MCP PATs, and SCIM."""
TRACECAT__AUTH_ALLOWED_DOMAINS = set(
    ((domains := os.getenv("TRACECAT__AUTH_ALLOWED_DOMAINS")) and domains.split(","))
    or []
)
"""Deprecated: This config has been moved into the settings service"""

TRACECAT__AUTH_MIN_PASSWORD_LENGTH = int(
    os.environ.get("TRACECAT__AUTH_MIN_PASSWORD_LENGTH") or 12
)

TRACECAT__AUTH_SUPERADMIN_EMAIL = os.environ.get("TRACECAT__AUTH_SUPERADMIN_EMAIL")
"""Email address that is allowed to become the first superuser. If not set, the first user logic is disabled for security."""

# OIDC Login Flow
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "").strip().rstrip("/")
"""OIDC issuer URL (without trailing slash). Required when oidc auth is enabled."""

if TRACECAT__AUTH_TYPES == {AuthType.OIDC} and not OIDC_ISSUER:
    raise ValueError(
        "OIDC_ISSUER must be set when TRACECAT__AUTH_TYPES includes 'oidc'"
    )

OIDC_CLIENT_ID = (
    os.environ.get("OIDC_CLIENT_ID") or os.environ.get("OAUTH_CLIENT_ID") or ""
)
OIDC_CLIENT_SECRET = (
    os.environ.get("OIDC_CLIENT_SECRET") or os.environ.get("OAUTH_CLIENT_SECRET") or ""
)
OIDC_CREDENTIALS__ARN = os.environ.get("OIDC_CREDENTIALS__ARN")
"""AWS Secrets Manager ARN of a JSON secret with ``clientId`` and ``clientSecret``.
Takes precedence over ``OIDC_CLIENT_ID`` and ``OIDC_CLIENT_SECRET``. Only the
API service reads it."""
OIDC_SCOPES = tuple(
    scope
    for scope in (
        os.environ.get("OIDC_SCOPES", "openid profile email").replace(",", " ").split()
    )
    if scope
)

# Backward-compatible aliases for legacy config names.
OAUTH_CLIENT_ID = OIDC_CLIENT_ID
OAUTH_CLIENT_SECRET = OIDC_CLIENT_SECRET
USER_AUTH_SECRET = os.environ.get("USER_AUTH_SECRET")
TRACECAT__DB_ENCRYPTION_KEY = os.environ.get("TRACECAT__DB_ENCRYPTION_KEY")
_db_encryption_algorithm_raw = (
    os.environ.get("TRACECAT__DB_ENCRYPTION_ALGORITHM") or DBEncryptionAlgorithm.FERNET
)
try:
    TRACECAT__DB_ENCRYPTION_ALGORITHM = DBEncryptionAlgorithm(
        _db_encryption_algorithm_raw.strip().lower()
    )
except ValueError as e:
    raise ValueError(
        "TRACECAT__DB_ENCRYPTION_ALGORITHM must be one of "
        f"{', '.join(DBEncryptionAlgorithm)} (got {_db_encryption_algorithm_raw!r})"
    ) from e
"""Cipher for new database writes (fernet|aes256gcm). Reads accept both."""


def _parse_db_encryption_previous_keys() -> tuple[str, ...]:
    raw = os.environ.get("TRACECAT__DB_ENCRYPTION_PREVIOUS_KEYS") or ""
    keys = tuple(key for part in raw.split(",") if (key := part.strip()))
    for index, key in enumerate(keys):
        try:
            decoded = base64.urlsafe_b64decode(key)
        except (binascii.Error, ValueError):
            decoded = b""
        if len(decoded) != 32:
            # Never echo the key itself; name its position instead.
            raise ValueError(
                f"TRACECAT__DB_ENCRYPTION_PREVIOUS_KEYS entry {index} is not "
                "32 url-safe base64-encoded bytes"
            )
    return keys


TRACECAT__DB_ENCRYPTION_PREVIOUS_KEYS = _parse_db_encryption_previous_keys()
"""Comma-separated retired DB encryption keys, used for reads only during rotation."""
TRACECAT__SIGNING_SECRET = os.environ.get("TRACECAT__SIGNING_SECRET")
TRACECAT__AWS_ASSUME_ROLE_ACCOUNT_ID = os.environ.get(
    "TRACECAT__AWS_ASSUME_ROLE_ACCOUNT_ID"
)
"""AWS account ID for Tracecat workloads that assume customer roles."""

TRACECAT__AWS_ASSUME_ROLE_PRINCIPAL_ARN = os.environ.get(
    "TRACECAT__AWS_ASSUME_ROLE_PRINCIPAL_ARN"
)
"""Dedicated AWS principal ARN used by Tracecat executors for customer AssumeRole."""

# SAML SSO


SAML_PUBLIC_ACS_URL = f"{TRACECAT__PUBLIC_APP_URL}/auth/saml/acs"

SAML_IDP_METADATA_URL = os.environ.get("SAML_IDP_METADATA_URL")
"""Sets the default SAML metadata URL for cold start."""

SAML_ALLOW_UNSOLICITED = env_bool("SAML_ALLOW_UNSOLICITED", default=False)
"""Whether to allow unsolicited SAML responses (default false)
Do not set to true if authn requests are signed are false
"""

SAML_AUTHN_REQUESTS_SIGNED = env_bool("SAML_AUTHN_REQUESTS_SIGNED", default=False)
"""Whether to require signed SAML authentication requests. (default false)
Do not set to true if authn requests are signed are false
"""

SAML_ACCEPTED_TIME_DIFF = int(os.environ.get("SAML_ACCEPTED_TIME_DIFF") or 3)
"""The time difference in seconds for SAML authentication."""

XMLSEC_BINARY_PATH = os.environ.get("XMLSEC_BINARY_PATH", "/usr/bin/xmlsec1")

SAML_CA_CERTS = os.environ.get("SAML_CA_CERTS")
"""Base64 encoded CA certificates for validating self-signed certificates."""

SAML_VERIFY_SSL_ENTITY = env_bool("SAML_VERIFY_SSL_ENTITY", default=True)
"""Whether to verify SSL certificates for general SAML entity operations."""

SAML_VERIFY_SSL_METADATA = env_bool("SAML_VERIFY_SSL_METADATA", default=True)
"""Whether to verify SSL certificates for SAML metadata operations."""

# === CORS config === #
# NOTE: If you are using Tracecat self-hosted, please replace with your
# own domain by setting the comma separated TRACECAT__ALLOW_ORIGINS env var.
TRACECAT__ALLOW_ORIGINS = os.environ.get("TRACECAT__ALLOW_ORIGINS") or None

# === Temporal config === #
TEMPORAL__CONNECT_RETRIES = int(os.environ.get("TEMPORAL__CONNECT_RETRIES") or 10)
TEMPORAL__CLUSTER_URL = os.environ.get(
    "TEMPORAL__CLUSTER_URL", "http://localhost:7233"
)  # AKA TEMPORAL_HOST_URL
TEMPORAL__CLUSTER_NAMESPACE = os.environ.get(
    "TEMPORAL__CLUSTER_NAMESPACE", "default"
)  # AKA TEMPORAL_NAMESPACE
TEMPORAL__CLUSTER_QUEUE = os.environ.get(
    "TEMPORAL__CLUSTER_QUEUE", "tracecat-task-queue"
)
TRACECAT__BACKGROUND_QUEUE = (
    os.environ.get("TRACECAT__BACKGROUND_QUEUE") or "shared-background-queue"
)
TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES = int(
    os.environ.get("TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES") or 10
)
if TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES < 1:
    raise ValueError(
        "TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES must be at least 1"
    )
TEMPORAL__API_KEY__ARN = os.environ.get("TEMPORAL__API_KEY__ARN")
TEMPORAL__API_KEY = os.environ.get("TEMPORAL__API_KEY")
TEMPORAL__CLIENT_RPC_TIMEOUT = os.environ.get("TEMPORAL__CLIENT_RPC_TIMEOUT") or "900"
"""RPC timeout for Temporal workflows in seconds (default 900 seconds)."""

TEMPORAL__TASK_TIMEOUT = os.environ.get("TEMPORAL__TASK_TIMEOUT") or "900"
"""Temporal workflow task timeout in seconds (default 900 seconds)."""

TEMPORAL__METRICS_PORT = os.environ.get("TEMPORAL__METRICS_PORT")
"""Port for the Temporal metrics server."""

TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS = bound_env(
    "TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS",
    30,
    lower=1,
)
"""Interval in seconds between Temporal task queue backlog polls."""

TEMPORAL__BACKLOG_POLL_METRICS_PORT = bound_env(
    "TEMPORAL__BACKLOG_POLL_METRICS_PORT",
    9000,
    lower=1,
    upper=65535,
)
"""HTTP port for the Temporal task queue backlog poller Prometheus metrics server."""


TEMPORAL__DISABLE_EAGER_ACTIVITY_EXECUTION = env_bool(
    "TEMPORAL__DISABLE_EAGER_ACTIVITY_EXECUTION", default=True
)
"""Disable eager activity execution for Temporal workflows."""
TEMPORAL__PAYLOAD_ENCRYPTION_ENABLED = env_bool(
    "TEMPORAL__PAYLOAD_ENCRYPTION_ENABLED", default=False
)
"""Enable application-layer encryption for Temporal payloads."""

TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING = os.environ.get(
    "TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING"
)
"""JSON keyring used to derive workspace-scoped Temporal payload keys."""

TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING_ARN = os.environ.get(
    "TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING_ARN"
)
"""AWS Secrets Manager ARN containing the Temporal payload encryption keyring."""

TRACECAT__WORKLOAD_IDENTITY_KEYRING = os.environ.get(
    "TRACECAT__WORKLOAD_IDENTITY_KEYRING"
)
"""API-only versioned JSON keyring that wraps and authenticates workload identity signing keys."""

TEMPORAL__PAYLOAD_ENCRYPTION_CACHE_TTL_SECONDS = int(
    os.environ.get("TEMPORAL__PAYLOAD_ENCRYPTION_CACHE_TTL_SECONDS") or 3600
)
"""TTL for cached derived Temporal payload keys."""

TEMPORAL__PAYLOAD_ENCRYPTION_CACHE_MAX_ITEMS = int(
    os.environ.get("TEMPORAL__PAYLOAD_ENCRYPTION_CACHE_MAX_ITEMS") or 4096
)
"""Maximum number of cached derived Temporal payload keys."""

# === Sentry config === #
SENTRY_ENVIRONMENT_OVERRIDE = os.environ.get("SENTRY_ENVIRONMENT_OVERRIDE")
"""Override the Sentry environment. If not set, defaults to '{app_env}-{temporal_namespace}'."""

# === Secrets manager config === #
TRACECAT__UNSAFE_DISABLE_SM_MASKING = env_bool(
    "TRACECAT__UNSAFE_DISABLE_SM_MASKING", default=False
)
"""Disable masking of secrets in the secrets manager.
    WARNING: This is only be used for testing and debugging purposes during
    development and should never be enabled in production.
"""

TRACECAT__UNSAFE_DISABLE_SECRET_ERROR_WITHHOLDING = env_bool(
    "TRACECAT__UNSAFE_DISABLE_SECRET_ERROR_WITHHOLDING", default=False
)
"""Legacy setting accepted by existing deployments; no longer changes behavior.
Action and expression errors always use selective masking of known secrets and
observed secret-derived values.
"""

# === M2M config === #
TRACECAT__SERVICE_KEY = os.environ.get("TRACECAT__SERVICE_KEY")
MAX_SERVICE_PREVIOUS_KEYS = 5


def _parse_service_previous_keys(primary_key: str | None) -> tuple[str, ...]:
    raw = os.environ.get("TRACECAT__SERVICE_PREVIOUS_KEYS") or ""
    seen: set[str] = {primary_key} if primary_key else set()
    keys: list[str] = []
    for part in raw.split(","):
        if (key := part.strip()) and key not in seen:
            keys.append(key)
            seen.add(key)
    if len(keys) > MAX_SERVICE_PREVIOUS_KEYS:
        # Never echo any key value in the error message.
        raise ValueError(
            f"TRACECAT__SERVICE_PREVIOUS_KEYS supports at most "
            f"{MAX_SERVICE_PREVIOUS_KEYS} keys (got {len(keys)})"
        )
    return tuple(keys)


TRACECAT__SERVICE_PREVIOUS_KEYS = _parse_service_previous_keys(TRACECAT__SERVICE_KEY)
"""Comma-separated previous service keys accepted for verification during rotation."""
TRACECAT__EXECUTOR_TOKEN_TTL_SECONDS = int(
    os.environ.get("TRACECAT__EXECUTOR_TOKEN_TTL_SECONDS") or 900
)
"""Executor JWT TTL in seconds (default: 900 seconds)."""

# === Remote registry === #
TRACECAT__ALLOWED_GIT_DOMAINS = set(
    os.environ.get(
        "TRACECAT__ALLOWED_GIT_DOMAINS", "github.com,gitlab.com,bitbucket.org"
    ).split(",")
)

# === Blob Storage Config === #

TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS = os.environ.get(
    "TRACECAT__BLOB_STORAGE_BUCKET_ATTACHMENTS", "tracecat-attachments"
)
"""Bucket for case attachments."""

TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY = os.environ.get(
    "TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY", "tracecat-registry"
)
"""Bucket for registry tarball files and versioned artifacts."""

TRACECAT__BLOB_STORAGE_BUCKET_SKILLS = os.environ.get(
    "TRACECAT__BLOB_STORAGE_BUCKET_SKILLS", "tracecat-skills"
)
"""Bucket for workspace skill blobs."""

TRACECAT__BLOB_STORAGE_ENDPOINT = os.environ.get("TRACECAT__BLOB_STORAGE_ENDPOINT", "")
"""Endpoint URL for blob storage."""

TRACECAT__BLOB_STORAGE_SSL_VERIFY = env_bool(
    "TRACECAT__BLOB_STORAGE_SSL_VERIFY", default=True
)
"""Verify TLS certificates when connecting to blob storage (S3/MinIO).

Set to false for self-hosted S3-compatible storage that terminates TLS with a
self-signed or otherwise unverifiable certificate. Defaults to true."""

TRACECAT__BLOB_STORAGE_MAX_ATTEMPTS = int(
    os.environ.get("TRACECAT__BLOB_STORAGE_MAX_ATTEMPTS") or 5
)
"""Total blob storage request attempts (initial try + retries) for transient
S3/MinIO failures. Uses botocore's "standard" retry mode with backoff."""

TRACECAT__BLOB_STORAGE_PRESIGNED_URL_ENDPOINT = os.environ.get(
    "TRACECAT__BLOB_STORAGE_PRESIGNED_URL_ENDPOINT", None
)
"""Public endpoint URL to use for presigned URLs."""

TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY = int(
    os.environ.get("TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY") or 10
)
"""Default expiry time for presigned URLs in seconds (default: 10 seconds for immediate use)."""

TRACECAT__DISABLE_PRESIGNED_URL_IP_CHECKING = env_bool(
    "TRACECAT__DISABLE_PRESIGNED_URL_IP_CHECKING", default=True
)
"""Disable client IP checking for presigned URLs. Set to false for production with public S3, true for local MinIO (default: true)."""

# Bucket for workflow data (externalized results, triggers, etc.)
TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW = os.environ.get(
    "TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW", "tracecat-workflow"
)
"""Bucket for externalized workflow data (action results, triggers, etc.)."""

TRACECAT__BLOB_STORAGE_BUCKET_AGENT = os.environ.get(
    "TRACECAT__BLOB_STORAGE_BUCKET_AGENT", "tracecat-agent"
)
"""Bucket for durable agent filesystem snapshots."""

TRACECAT__WORKFLOW_ARTIFACT_RETENTION_DAYS = int(
    os.environ.get("TRACECAT__WORKFLOW_ARTIFACT_RETENTION_DAYS") or 30
)
"""Retention period in days for workflow artifacts in blob storage.

Objects older than this will be automatically deleted via S3 lifecycle rules.
Set to 0 to disable automatic expiration.
Default: 30 days (matches Temporal Cloud workflow history retention).
"""

# === Result Externalization Config === #
TRACECAT__RESULT_EXTERNALIZATION_ENABLED = env_bool(
    "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", default=True
)
"""Enable externalization of large action results and triggers to S3/MinIO.

When enabled, payloads exceeding the threshold are stored in blob storage with
only a small reference kept in Temporal workflow history. This prevents history
bloat for workflows with large payloads.

Default: true.
"""

TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES = int(
    os.environ.get("TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES") or 128 * 1024
)
"""Threshold in bytes above which payloads are externalized to blob storage.

Payloads smaller than this are kept inline in workflow history.
Default: 128 KB.
"""

TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED = env_bool(
    "TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED", default=False
)
"""Allow DSL workflows to rescue action results inline when S3 persistence fails.

When enabled, ``execute_action_activity`` may return a masked result up to
1 MiB inline (``PendingResultPersistence``) if in-activity storage retries
exhaust on a transient transport error. The workflow then persists it via a
dedicated write-only activity retried without re-running the action.

History budget: each deferred result is recorded twice in Temporal workflow
history (the ``execute_action_activity`` completion and the scheduled
``persist_action_result_activity`` input), costing roughly 2x its payload size
in history. A ``for_each`` or fan-out with ~25 deferred 1 MiB results reaches
Temporal's 50 MiB workflow history size cap.

Defaults to ``False`` for one rolling deploy so all DSL workers, executor
workers, and history readers understand ``PendingResultPersistence`` before
it is enabled.
"""

# === Collection Manifests Config === #
TRACECAT__COLLECTION_MANIFESTS_ENABLED = env_bool(
    "TRACECAT__COLLECTION_MANIFESTS_ENABLED", default=False
)
"""Feature gate for CollectionObject emission.

When enabled, large collections (above thresholds) are stored as chunked manifests
in blob storage, with only a small handle kept in Temporal workflow history.
When disabled (default), large collections use legacy InlineObject/ExternalObject.
"""

TRACECAT__COLLECTION_CHUNK_SIZE = int(
    os.environ.get("TRACECAT__COLLECTION_CHUNK_SIZE") or 256
)
"""Number of items per chunk in collection manifests. Default: 256."""

TRACECAT__COLLECTION_INLINE_MAX_ITEMS = int(
    os.environ.get("TRACECAT__COLLECTION_INLINE_MAX_ITEMS") or 100
)
"""Maximum items before using CollectionObject. Below this, use InlineObject/ExternalObject."""

TRACECAT__COLLECTION_INLINE_MAX_BYTES = int(
    os.environ.get("TRACECAT__COLLECTION_INLINE_MAX_BYTES") or 256 * 1024
)
"""Maximum bytes before using CollectionObject. Default: 256 KB."""

# === Local registry === #
TRACECAT__LOCAL_REPOSITORY_ENABLED = env_bool(
    "TRACECAT__LOCAL_REPOSITORY_ENABLED", default=False
)
TRACECAT__LOCAL_REPOSITORY_PATH = os.getenv("TRACECAT__LOCAL_REPOSITORY_PATH")
TRACECAT__LOCAL_REPOSITORY_CONTAINER_PATH = "/app/local_registry"

# === Python Script Execution (nsjail Sandbox) === #
TRACECAT__SANDBOX_NSJAIL_PATH = os.environ.get(
    "TRACECAT__SANDBOX_NSJAIL_PATH", "/usr/local/bin/nsjail"
)
"""Path to the nsjail binary for sandbox execution."""

TRACECAT__SANDBOX_ROOTFS_PATH = os.environ.get(
    "TRACECAT__SANDBOX_ROOTFS_PATH", "/var/lib/tracecat/sandbox-rootfs"
)
"""Path to the sandbox rootfs directory containing Python 3.12 + uv.

Used by both action sandbox and agent sandbox. Runtime code is copied
to job directory at spawn time, site-packages mounted read-only.
"""

TRACECAT__SANDBOX_CACHE_DIR = os.environ.get(
    "TRACECAT__SANDBOX_CACHE_DIR", "/var/lib/tracecat/sandbox-cache"
)
"""Base directory for sandbox caching (packages, uv cache)."""

TRACECAT__AGENT_FS_CACHE_DIR = os.environ.get(
    "TRACECAT__AGENT_FS_CACHE_DIR",
    f"{TRACECAT__SANDBOX_CACHE_DIR}/agent-fs",
)
"""Worker-local staging directory for agent filesystem snapshot archives."""

TRACECAT__AGENT_FS_MAX_UNCOMPRESSED_BYTES = int(
    os.environ.get("TRACECAT__AGENT_FS_MAX_UNCOMPRESSED_BYTES") or 1024 * 1024 * 1024
)
"""Maximum uncompressed bytes allowed in one agent filesystem snapshot."""

TRACECAT__AGENT_FS_MAX_FILE_COUNT = int(
    os.environ.get("TRACECAT__AGENT_FS_MAX_FILE_COUNT") or 50_000
)
"""Maximum number of regular files allowed in one agent filesystem snapshot."""

TRACECAT__SANDBOX_DEFAULT_TIMEOUT = int(
    os.environ.get("TRACECAT__SANDBOX_DEFAULT_TIMEOUT") or 300
)
"""Default timeout for sandbox script execution in seconds."""

TRACECAT__SANDBOX_DEFAULT_MEMORY_MB = int(
    os.environ.get("TRACECAT__SANDBOX_DEFAULT_MEMORY_MB") or 2048
)
"""Aggregate cgroup memory budget for action and Python sandboxes in MiB."""
if TRACECAT__SANDBOX_DEFAULT_MEMORY_MB <= 0:
    raise ValueError("TRACECAT__SANDBOX_DEFAULT_MEMORY_MB must be positive")

_sandbox_address_space_mb = os.environ.get(
    "TRACECAT__SANDBOX_ADDRESS_SPACE_MB", ""
).strip()
TRACECAT__SANDBOX_ADDRESS_SPACE_MB = (
    int(_sandbox_address_space_mb) if _sandbox_address_space_mb else None
)
"""Per-process address-space cap in MiB.

Unset means uncapped under the sandbox cgroup memory limit, which bounds RAM;
without that cgroup it defaults to twice the memory budget.
"""
if (
    TRACECAT__SANDBOX_ADDRESS_SPACE_MB is not None
    and TRACECAT__SANDBOX_ADDRESS_SPACE_MB <= 0
):
    raise ValueError("TRACECAT__SANDBOX_ADDRESS_SPACE_MB must be positive")

TRACECAT__SANDBOX_PYPI_INDEX_URL = os.environ.get(
    "TRACECAT__SANDBOX_PYPI_INDEX_URL", "https://pypi.org/simple"
)
"""Primary PyPI index URL for package installation. Supports private mirrors and air-gapped deployments."""

TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS = [
    url.strip()
    for url in os.environ.get("TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS", "").split(",")
    if url.strip()
]
"""Additional PyPI index URLs (comma-separated). Used as fallback sources for package installation."""


def env_networks(
    name: str, *, default: tuple[IPv4Network | IPv6Network, ...] = ()
) -> tuple[IPv4Network | IPv6Network, ...]:
    """Parse a comma-separated environment variable into validated IP networks.

    Args:
        name: Environment variable name.
        default: Networks returned when the variable is unset or blank.

    Returns:
        Parsed IPv4 and IPv6 networks in configured order.

    Raises:
        ValueError: If any configured value is not a valid CIDR or IP address.
    """
    raw_value = os.environ.get(name, "")
    if not raw_value.strip():
        return default
    networks: list[IPv4Network | IPv6Network] = []
    for value in raw_value.split(","):
        stripped = value.strip()
        if not stripped:
            continue
        try:
            networks.append(ip_network(stripped))
        except ValueError as exc:
            raise ValueError(f"{name} contains an invalid CIDR: {stripped!r}") from exc
    return tuple(networks)


def env_ports(name: str, *, default: tuple[int, ...]) -> tuple[int, ...]:
    """Parse unique TCP/UDP ports from a comma-separated environment variable."""
    raw_value = os.environ.get(name)
    if raw_value is None or not raw_value.strip():
        return default

    ports: list[int] = []
    for value in raw_value.split(","):
        stripped = value.strip()
        if not stripped:
            continue
        try:
            port = int(stripped)
        except ValueError as exc:
            raise ValueError(f"{name} contains an invalid port: {stripped!r}") from exc
        if not 1 <= port <= 65535:
            raise ValueError(f"{name} contains an invalid port: {stripped!r}")
        if port not in ports:
            ports.append(port)
    return tuple(ports)


TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS = env_networks(
    "TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS"
)
"""Operator-only exceptions for caller-controlled MCP and LLM HTTP destinations.

Empty by default. Configure exact IPs or narrow CIDRs only for intentional private
integrations. Every workspace using these clients can reach an allowed address.
Set this in the process/container environment, not workspace or action inputs.
"""

TRACECAT__PLATFORM_ADMIN_IP_ALLOWLIST_BYPASS = env_bool(
    "TRACECAT__PLATFORM_ADMIN_IP_ALLOWLIST_BYPASS", default=False
)
"""Break-glass override that skips the platform admin IP allowlist.

Lets operators recover platform admin access after a lockout. Organization IP
allowlists are unaffected.
"""

TRACECAT__PLATFORM_ADMIN_MFA_BYPASS = env_bool(
    "TRACECAT__PLATFORM_ADMIN_MFA_BYPASS", default=False
)
"""Break-glass override that skips security key (MFA) checks for platform admins.

Skips both the sign-in challenge and step-up verification for platform
superusers so operators can recover access after losing every security key.
Organization members are unaffected.
"""

TRACECAT__MFA_STEP_UP_MAX_AGE_SECONDS = bound_env(
    "TRACECAT__MFA_STEP_UP_MAX_AGE_SECONDS", 300, lower=30, upper=3600
)
"""How long a security key verification satisfies step-up checks (30 s to 1 h)."""

TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS = env_networks(
    "TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS",
    default=(
        ip_network("127.0.0.0/8"),
        ip_network("::1/128"),
        ip_network("10.0.0.0/8"),
        ip_network("172.16.0.0/12"),
        ip_network("192.168.0.0/16"),
        ip_network("169.254.0.0/16"),
        ip_network("fc00::/7"),
    ),
)
"""CIDRs of proxies behind which the API runs (Caddy, the UI container, a load
balancer). X-Forwarded-For entries from these hops are skipped when resolving
the client IP for audit attribution."""

TRACECAT__SANDBOX_INSTALL_ALLOWED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_INSTALL_ALLOWED_EGRESS_CIDRS"
)
"""Private CIDRs reachable only while installing sandbox dependencies."""

TRACECAT__SANDBOX_INSTALL_ALLOWED_EGRESS_TCP_PORTS = env_ports(
    "TRACECAT__SANDBOX_INSTALL_ALLOWED_EGRESS_TCP_PORTS",
    default=(80, 443),
)
"""TCP ports allowed to install-only private CIDRs."""

TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_CIDRS"
)
"""Private CIDRs reachable only while acquiring custom registry sources."""

TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_TCP_PORTS = env_ports(
    "TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_TCP_PORTS",
    default=(22,),
)
"""TCP ports allowed to registry-only private CIDRs."""

TRACECAT__SANDBOX_SCRIPT_ALLOWED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_SCRIPT_ALLOWED_EGRESS_CIDRS"
)
"""Private CIDRs reachable by network-enabled Python script sandboxes."""

TRACECAT__SANDBOX_SCRIPT_ALLOWED_EGRESS_TCP_PORTS = env_ports(
    "TRACECAT__SANDBOX_SCRIPT_ALLOWED_EGRESS_TCP_PORTS",
    default=(443,),
)
"""TCP ports allowed to script-only private CIDRs."""

TRACECAT__SANDBOX_ACTION_ALLOWED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_ACTION_ALLOWED_EGRESS_CIDRS"
)
"""Private CIDRs reachable by action sandboxes."""

TRACECAT__SANDBOX_ACTION_ALLOWED_EGRESS_TCP_PORTS = env_ports(
    "TRACECAT__SANDBOX_ACTION_ALLOWED_EGRESS_TCP_PORTS",
    default=(443,),
)
"""TCP ports allowed to action-only private CIDRs."""

TRACECAT__SANDBOX_AGENT_ALLOWED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_AGENT_ALLOWED_EGRESS_CIDRS"
)
"""Private CIDRs reachable by internet-enabled agent sandboxes."""

TRACECAT__SANDBOX_AGENT_ALLOWED_EGRESS_TCP_PORTS = env_ports(
    "TRACECAT__SANDBOX_AGENT_ALLOWED_EGRESS_TCP_PORTS",
    default=(443,),
)
"""TCP ports allowed to agent-only private CIDRs."""

TRACECAT__SANDBOX_BLOCKED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_BLOCKED_EGRESS_CIDRS"
)
"""Deployment-specific CIDRs blocked in addition to the filtered baseline."""

TRACECAT__SANDBOX_DNS_ALLOWED_EGRESS_CIDRS = env_networks(
    "TRACECAT__SANDBOX_DNS_ALLOWED_EGRESS_CIDRS"
)
"""Additional CIDRs reachable from sandboxes on TCP/UDP port 53 only.

CNIs with socket-level load balancing (for example Cilium with socket LB)
rewrite the resolver ClusterIP to a backend pod IP before the packet reaches
NSTUN. List the backend CIDR here so DNS to those addresses is allowed."""

TRACECAT__SANDBOX_ALLOW_PUBLIC_IPV6_EGRESS = env_bool(
    "TRACECAT__SANDBOX_ALLOW_PUBLIC_IPV6_EGRESS", default=False
)
"""Allow filtered sandboxes to reach public IPv6 destinations."""

# === Execution isolation === #
TRACECAT__EXECUTOR_BACKEND = ExecutorBackendType.from_config(
    os.environ.get("TRACECAT__EXECUTOR_BACKEND")
)
"""Execution mode for actions, agents, registry sync, and Python scripts.

- 'direct' (default): Run subprocesses without nsjail.
- 'nsjail': Require nsjail isolation. Requires Linux, the nsjail binary,
  sandbox rootfs, and the required container capabilities.
- 'ephemeral': Compatibility alias for 'nsjail'.
"""

TRACECAT__EXECUTOR_CLIENT_TIMEOUT = float(
    os.environ.get("TRACECAT__EXECUTOR_CLIENT_TIMEOUT") or 300
)
"""Maximum seconds one action function call may run (default: 300s).

The executor caps each UDF subprocess call at this value and uses it as the
action timeout when the timeout is 0. Template totals and run_python follow the
action's own timeout. Agent services also use it to bound executor tool calls."""

TRACECAT__EXECUTOR_ACTIVITY_PLATFORM_TIMEOUT = float(
    os.environ.get("TRACECAT__EXECUTOR_ACTIVITY_PLATFORM_TIMEOUT") or 600
)
"""Seconds added to an action's timeout for the executor activity's start-to-close timeout.

The action timeout budgets only the action function call. This allowance covers
platform work in the same activity (context materialization, secret resolution,
registry artifacts, sandbox startup, and result storage)."""

TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE = float(
    os.environ.get("TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE") or 60
)
"""Seconds an action subprocess may run beyond the action timeout before it is killed.

Covers sandbox startup, imports, and result serialization around the timed
function call, which the action runner enforces itself."""

# === Action Gateway === #
TRACECAT__ACTION_GATEWAY_SOCKET = (
    os.environ.get("TRACECAT__ACTION_GATEWAY_SOCKET")
    or "/var/run/tracecat/action-gateway.sock"
)
"""Unix socket path for the executor-local action gateway."""

# === Action Executor Sandbox === #
TRACECAT__EXECUTOR_TRACECAT_APP_DIR = os.environ.get(
    "TRACECAT__EXECUTOR_TRACECAT_APP_DIR", ""
)
"""Path to the tracecat package directory for sandbox mounting.
If not set, will be auto-detected from the installed tracecat package location.
"""

TRACECAT__EXECUTOR_SITE_PACKAGES_DIR = os.environ.get(
    "TRACECAT__EXECUTOR_SITE_PACKAGES_DIR", ""
)
"""Path to the Python site-packages directory containing tracecat dependencies.
If not set, will be auto-detected from a known dependency's location.
"""

# === Agent Sandbox (NSJail for ClaudeAgentRuntime) === #
TRACECAT__AGENT_SANDBOX_TIMEOUT = int(
    os.environ.get("TRACECAT__AGENT_SANDBOX_TIMEOUT")
    or AGENT_SANDBOX_TIMEOUT_SECONDS_DEFAULT
)
"""Ceiling for agent execution timeouts in seconds.

Per-action agent timeouts clamp to [min(AGENT_TIMEOUT_SECONDS_FLOOR, this), this].
"""

TRACECAT__AGENT_EXECUTOR_GRACEFUL_SHUTDOWN_TIMEOUT = int(
    os.environ.get("TRACECAT__AGENT_EXECUTOR_GRACEFUL_SHUTDOWN_TIMEOUT")
    or (TRACECAT__AGENT_SANDBOX_TIMEOUT + AGENT_TIMEOUT_CLEANUP_BUFFER_SECONDS)
)
"""Agent executor worker drain timeout in seconds.

Defaults to the agent timeout ceiling plus the cleanup buffer so planned
worker shutdowns can let active agent activities finish.
"""

TRACECAT__AGENT_SANDBOX_MEMORY_MB = int(
    os.environ.get("TRACECAT__AGENT_SANDBOX_MEMORY_MB") or 4096
)
"""Default memory limit for agent sandbox execution in megabytes (4 GiB)."""

TRACECAT__LITELLM_PORT = int(os.environ.get("TRACECAT__LITELLM_PORT") or 4000)
"""Bind port for the managed LiteLLM service."""

TRACECAT__LITELLM_NUM_WORKERS = int(
    os.environ.get("TRACECAT__LITELLM_NUM_WORKERS") or 2
)
"""Number of uvicorn workers for the managed LiteLLM service."""

TRACECAT__LITELLM_BASE_URL = os.environ.get(
    "TRACECAT__LITELLM_BASE_URL", f"http://127.0.0.1:{TRACECAT__LITELLM_PORT}"
)
"""Internal base URL for the managed LiteLLM service."""

TRACECAT__LLM_PROXY_READ_TIMEOUT = float(
    os.environ.get("TRACECAT__LLM_PROXY_READ_TIMEOUT") or 600.0
)
"""Read timeout for the LLM socket proxy in seconds (default: 10 minutes)."""


TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS") or 60.0
)
"""TTL for process-local LLM gateway credential cache entries in seconds."""

TRACECAT__LLM_GATEWAY_HEALTHCHECK_INTERVAL_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_HEALTHCHECK_INTERVAL_SECONDS") or 30.0
)
"""Interval between LLM gateway readiness checks in seconds."""

TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS") or 2.0
)
"""Default timeout for LLM gateway readiness checks in seconds."""

TRACECAT__LLM_GATEWAY_CONNECT_TIMEOUT_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_CONNECT_TIMEOUT_SECONDS")
    or TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS
)
"""Connect timeout for LLM gateway requests in seconds."""

TRACECAT__LLM_GATEWAY_READ_TIMEOUT_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_READ_TIMEOUT_SECONDS")
    or TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS
)
"""Read timeout for LLM gateway requests in seconds."""

TRACECAT__LLM_GATEWAY_WRITE_TIMEOUT_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_WRITE_TIMEOUT_SECONDS")
    or TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS
)
"""Write timeout for LLM gateway requests in seconds."""

TRACECAT__LLM_GATEWAY_POOL_TIMEOUT_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_POOL_TIMEOUT_SECONDS")
    or TRACECAT__LLM_GATEWAY_HEALTHCHECK_TIMEOUT_SECONDS
)
"""Pool timeout for LLM gateway requests in seconds."""

TRACECAT__LLM_GATEWAY_FAILURE_THRESHOLD = int(
    os.environ.get("TRACECAT__LLM_GATEWAY_FAILURE_THRESHOLD") or 3
)
"""Number of consecutive LLM gateway failures before failing the worker."""

TRACECAT__LLM_GATEWAY_STATUS_LOG_INTERVAL_SECONDS = float(
    os.environ.get("TRACECAT__LLM_GATEWAY_STATUS_LOG_INTERVAL_SECONDS") or 30.0
)
"""Interval between periodic LLM gateway status heartbeat logs in seconds."""

TRACECAT__AGENT_QUEUE = os.environ.get("TRACECAT__AGENT_QUEUE", "shared-agent-queue")
"""Task queue for the AgentWorker (Temporal workflow queue).

This is the dedicated queue for agent workflow execution, separate from the main
tracecat-task-queue used by DSLWorkflow."""

TRACECAT__AGENT_EXECUTOR_QUEUE = os.environ.get(
    "TRACECAT__AGENT_EXECUTOR_QUEUE", "shared-agent-executor-queue"
)
"""Task queue for the AgentExecutorWorker.

This queue is reserved for `run_agent_activity` so agent runtime capacity can be
provisioned independently from agent workflow/control-plane work."""

# Sibling poller settings (TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS,
# TEMPORAL__BACKLOG_POLL_METRICS_PORT) live in the Temporal config section above.
_DEFAULT_TEMPORAL_BACKLOG_POLL_QUEUES = ",".join(
    (
        f"{TEMPORAL__CLUSTER_QUEUE}:workflow",
        f"{TEMPORAL__CLUSTER_QUEUE}:activity",
        f"{TRACECAT__AGENT_QUEUE}:workflow",
        f"{TRACECAT__AGENT_QUEUE}:activity",
        f"{TRACECAT__EXECUTOR_QUEUE}:workflow",
        f"{TRACECAT__EXECUTOR_QUEUE}:activity",
        f"{TRACECAT__AGENT_EXECUTOR_QUEUE}:activity",
        f"{TRACECAT__BACKGROUND_QUEUE}:workflow",
        f"{TRACECAT__BACKGROUND_QUEUE}:activity",
    )
)
TEMPORAL__BACKLOG_POLL_QUEUES = (
    os.environ.get("TEMPORAL__BACKLOG_POLL_QUEUES") or ""
).strip() or _DEFAULT_TEMPORAL_BACKLOG_POLL_QUEUES
"""Comma-separated ``<task_queue>:<workflow|activity>`` targets polled for backlog metrics."""

TRACECAT__AGENT_SESSION_BACKEND = (
    os.environ.get("TRACECAT__AGENT_SESSION_BACKEND") or "oss"
)
"""Agent backend for new sessions whose caller does not choose one.

Applies to workspace, agent preset, preset builder, case and external channel
(Slack) sessions, including case-comment and MCP preset runs, for organizations
entitled to non-default backends. Workflow runs keep the built-in backend."""

# === Workflow start pacing === #
TRACECAT__WORKFLOW_START_PACING_LIMITS_CACHE_SECONDS = max(
    0.0,
    float(
        os.environ.get("TRACECAT__WORKFLOW_START_PACING_LIMITS_CACHE_SECONDS") or 30.0
    ),
)
"""How long the API process caches an org's start rate and burst."""

TEMPORAL__MAX_CACHED_WORKFLOWS = int(
    os.environ.get("TEMPORAL__MAX_CACHED_WORKFLOWS") or 1000
)
"""Workflows the DSL worker keeps cached in memory (Temporal SDK default 1000).
Lower it to bound worker memory; 0 disables the cache and sticky queues.
The agent worker reads the same variable but defaults to 200."""

# === Rate Limiting === #
TRACECAT__RATE_LIMIT_ENABLED = env_bool("TRACECAT__RATE_LIMIT_ENABLED", default=True)
"""Whether rate limiting is enabled for the executor service."""

TRACECAT__RATE_LIMIT_RATE = float(os.environ.get("TRACECAT__RATE_LIMIT_RATE") or 40.0)
"""The rate at which tokens are added to the bucket (tokens per second)."""

TRACECAT__RATE_LIMIT_CAPACITY = float(
    os.environ.get("TRACECAT__RATE_LIMIT_CAPACITY") or 80.0
)
"""The maximum number of tokens the bucket can hold."""

TRACECAT__RATE_LIMIT_WINDOW_SIZE = int(
    os.environ.get("TRACECAT__RATE_LIMIT_WINDOW_SIZE") or 60
)
"""The time window in seconds for rate limiting."""

TRACECAT__RATE_LIMIT_BY_IP = env_bool("TRACECAT__RATE_LIMIT_BY_IP", default=True)
"""Whether to rate limit by client IP."""

TRACECAT__RATE_LIMIT_BY_ENDPOINT = env_bool(
    "TRACECAT__RATE_LIMIT_BY_ENDPOINT", default=True
)
"""Whether to rate limit by endpoint."""

TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES = int(
    os.environ.get("TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES") or 5 * 1024**3
)
"""The maximum size of a payload in bytes the executor can return.

Defaults to 5 GiB, the largest single-object upload S3 and MinIO accept.
Results above ``TRACECAT__RESULT_EXTERNALIZATION_THRESHOLD_BYTES`` are
externalized to blob storage with a single PUT, so the object store's
single-upload cap is the effective ceiling on an action's result.
"""

TRACECAT__WORKFLOW_OWNED_USER_RETRIES = env_bool(
    "TRACECAT__WORKFLOW_OWNED_USER_RETRIES", default=False
)
"""Whether DSLWorkflow owns bounded user retries while Temporal owns platform retries.

When enabled, ``execute_action_activity`` runs with uncapped Temporal platform
retries (``maximum_attempts=0``) and returns a transport marker for retryable
user failures so ``DSLWorkflow`` owns user retry attempts and backoff.
Deploy 1 keeps this off by default until all workers support the protocol.
"""

TRACECAT__EXECUTOR_MAX_MATERIALIZED_CONTEXT_BYTES = int(
    os.environ.get("TRACECAT__EXECUTOR_MAX_MATERIALIZED_CONTEXT_BYTES")
    or 256 * 1024 * 1024
)
"""Maximum aggregate externalized bytes materialized into an action context (0 disables)."""

TRACECAT__EXECUTOR_MAX_STDOUT_BYTES = int(
    os.environ.get("TRACECAT__EXECUTOR_MAX_STDOUT_BYTES") or 256 * 1024 * 1024
)
"""Maximum direct-subprocess stdout bytes parsed by the executor host (0 disables)."""

TRACECAT__EXECUTOR_MAX_FOR_EACH_RESULT_BYTES = int(
    os.environ.get("TRACECAT__EXECUTOR_MAX_FOR_EACH_RESULT_BYTES") or 256 * 1024 * 1024
)
"""Maximum cumulative estimated result bytes across for_each items (0 disables)."""

TRACECAT__EXECUTOR_MAX_MASK_WALK_NODES = int(
    os.environ.get("TRACECAT__EXECUTOR_MAX_MASK_WALK_NODES") or 2_000_000
)
"""Maximum object nodes traversed during executor secret masking (0 disables)."""

TRACECAT__SANDBOX_PACKAGE_CACHE_MAX_BYTES = int(
    os.environ.get("TRACECAT__SANDBOX_PACKAGE_CACHE_MAX_BYTES") or 5 * 1024**3
)
"""Maximum aggregate bytes promoted from a sandbox package cache."""

TRACECAT__SANDBOX_PACKAGE_CACHE_MAX_ENTRIES = int(
    os.environ.get("TRACECAT__SANDBOX_PACKAGE_CACHE_MAX_ENTRIES") or 200_000
)
"""Maximum entries promoted from a sandbox package cache."""

TRACECAT__MAX_FILE_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_FILE_SIZE_BYTES") or 20 * 1024 * 1024  # Default 20MB
)
"""The maximum size for file handling (e.g., uploads, downloads) in bytes. Defaults to 20MB."""

TRACECAT__MAX_TABLE_IMPORT_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_TABLE_IMPORT_SIZE_BYTES") or 5 * 1024 * 1024
)
"""Maximum CSV upload size for table imports in bytes. Defaults to 5MB."""

TRACECAT__MAX_UPLOAD_FILES_COUNT = int(
    os.environ.get("TRACECAT__MAX_UPLOAD_FILES_COUNT") or 5
)
"""The maximum number of files that can be uploaded at once. Defaults to 5."""

TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES") or 100 * 1024 * 1024
)
"""The maximum size of the aggregate upload size in bytes. Defaults to 100MB."""

TRACECAT__MAX_SKILL_FILE_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_SKILL_FILE_SIZE_BYTES") or 20 * 1024 * 1024
)
"""Maximum size of one skill file in bytes. Defaults to 20 MiB."""

TRACECAT__MAX_SKILL_FILES_COUNT = int(
    os.environ.get("TRACECAT__MAX_SKILL_FILES_COUNT") or 1_000
)
"""Maximum number of files in one skill draft. Defaults to 1,000."""

TRACECAT__MAX_SKILL_TRANSFER_FILES_COUNT = int(
    os.environ.get("TRACECAT__MAX_SKILL_TRANSFER_FILES_COUNT") or 64
)
"""Maximum number of files in one staged skill transfer. Defaults to 64."""

TRACECAT__MAX_SKILL_TOTAL_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_SKILL_TOTAL_SIZE_BYTES") or 100 * 1024 * 1024
)
"""Maximum aggregate size of one skill draft in bytes. Defaults to 100 MiB."""

TRACECAT__MAX_SKILL_MANIFEST_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_SKILL_MANIFEST_SIZE_BYTES") or 256 * 1024
)
"""Maximum size of a root skill SKILL.md manifest. Defaults to 256 KiB."""

# === System PATH config === #
TRACECAT__SYSTEM_PATH = os.environ.get(
    "TRACECAT__SYSTEM_PATH", "/usr/local/bin:/usr/bin:/bin"
)
"""System PATH for subprocess execution. Includes common binary locations."""

# === Concurrency Limits === #
TRACECAT__S3_CONCURRENCY_LIMIT = int(
    os.environ.get("TRACECAT__S3_CONCURRENCY_LIMIT") or 50
)
"""Maximum number of concurrent S3 operations to prevent resource exhaustion. Defaults to 50."""

# === API List/Search Limits === #
TRACECAT__LIMIT_MIN = 1
"""Minimum list/search page size."""

TRACECAT__LIMIT_AGG_GROUPS_MAX = bound_env(
    "TRACECAT__LIMIT_AGG_GROUPS_MAX",
    1000,
    lower=1,
)
"""Maximum number of groups returned by an aggregation query."""

TRACECAT__LIMIT_AGG_GROUPS_DEFAULT = bound_env(
    "TRACECAT__LIMIT_AGG_GROUPS_DEFAULT",
    100,
    lower=1,
    upper=TRACECAT__LIMIT_AGG_GROUPS_MAX,
)
"""Default number of groups returned by an aggregation query."""

POSTGRES_STATEMENT_TIMEOUT_MAX_MS = 2_147_483_647
"""Largest PostgreSQL statement timeout accepted in milliseconds."""

TRACECAT__AGG_STATEMENT_TIMEOUT_MS = bound_env(
    "TRACECAT__AGG_STATEMENT_TIMEOUT_MS",
    30_000,
    lower=1,
    upper=POSTGRES_STATEMENT_TIMEOUT_MAX_MS,
)
"""PostgreSQL statement timeout for aggregation queries, in milliseconds."""

TRACECAT__CASE_SEARCH_STATEMENT_TIMEOUT_MS = bound_env(
    "TRACECAT__CASE_SEARCH_STATEMENT_TIMEOUT_MS",
    30_000,
    lower=1,
    upper=POSTGRES_STATEMENT_TIMEOUT_MAX_MS,
)
"""PostgreSQL statement timeout for case text search, in milliseconds.

A slow search holds a pooled database connection for up to this long.
"""

TRACECAT__LIMIT_DEFAULT = 20
"""Default list/search page size."""

TRACECAT__LIMIT_CURSOR_MAX = 200
"""Maximum page size for cursor-pagination and case list/search endpoints."""

TRACECAT__LIMIT_WORKFLOW_LIST_MIN = 0
"""Minimum workflow list limit (0 means unpaginated/all)."""

TRACECAT__LIMIT_AGENT_SESSIONS_DEFAULT = 50
"""Default page size for agent session listing."""

TRACECAT__LIMIT_REGISTRY_VERSIONS_DEFAULT = 50
"""Default page size for registry version listing."""

TRACECAT__LIMIT_COMMITS_DEFAULT = 10
"""Default page size for commit listing endpoints."""

TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_DEFAULT = 100
"""Default page size for workflow execution listing."""

TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_MAX = 1000
"""Maximum page size for workflow execution listing."""

TRACECAT__LIMIT_TABLE_SEARCH_DEFAULT = min(100, TRACECAT__LIMIT_CURSOR_MAX)
"""Default page size for internal table search."""

TRACECAT__LIMIT_TABLE_DOWNLOAD_MAX = 1000
"""Maximum row count for internal table downloads."""

TRACECAT__LIMIT_TABLE_DOWNLOAD_DEFAULT = TRACECAT__LIMIT_TABLE_DOWNLOAD_MAX
"""Default row count for internal table download."""

# === API Lifecycle === #
TRACECAT__API_TASK_DRAIN_TIMEOUT = float(
    os.environ.get("TRACECAT__API_TASK_DRAIN_TIMEOUT") or 10.0
)
"""Seconds to let finite in-process API tasks finish during shutdown.

Stoppable consumers (e.g. case triggers) are signalled to finish in-flight
work and are awaited alongside finite startup tasks (e.g. registry sync) for
this duration. Stragglers are then cancelled and get the same duration again
for cleanup; non-stoppable long-running tasks are cancelled immediately. The
deployment's termination grace period must exceed twice this value for full
coverage.
"""

# === Context Compression === #
TRACECAT__CONTEXT_COMPRESSION_ENABLED = env_bool(
    "TRACECAT__CONTEXT_COMPRESSION_ENABLED", default=False
)
"""Enable compression of large action results in workflow contexts. Defaults to False."""

TRACECAT__CONTEXT_COMPRESSION_THRESHOLD_KB = int(
    os.environ.get("TRACECAT__CONTEXT_COMPRESSION_THRESHOLD_KB") or 16
)
"""Threshold in KB above which action results are compressed. Defaults to 16KB."""

TRACECAT__CONTEXT_COMPRESSION_ALGORITHM = os.environ.get(
    "TRACECAT__CONTEXT_COMPRESSION_ALGORITHM", "zstd"
)
"""Compression algorithm to use. Supported: zstd, gzip, brotli. Defaults to zstd."""

TRACECAT__WORKFLOW_RETURN_STRATEGY: Literal["context", "minimal"] = cast(
    Literal["context", "minimal"],
    os.environ.get("TRACECAT__WORKFLOW_RETURN_STRATEGY", "minimal").lower(),
)
"""Strategy to use when returning a value from a workflow. Supported: context, minimal. Defaults to minimal."""

# === Redis config === #
REDIS_CHAT_TTL_SECONDS = int(
    os.environ.get("REDIS_CHAT_TTL_SECONDS") or 3 * 24 * 60 * 60  # 3 days
)
"""TTL for Redis chat history streams in seconds. Defaults to 3 days."""

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
"""URL for the Redis instance. Required for Redis chat history."""

REDIS_URL__ARN = os.environ.get("REDIS_URL__ARN")
"""(AWS only) ARN of the secret containing the Redis URL."""


def _parse_redis_auth() -> RedisAuth:
    raw_mode = (os.environ.get("REDIS_AUTH_MODE") or "password").strip().lower()
    try:
        mode = RedisAuthMode(raw_mode)
    except ValueError as e:
        raise ValueError(
            f"REDIS_AUTH_MODE must be one of {', '.join(RedisAuthMode)} (got {raw_mode!r})"
        ) from e
    match mode:
        case RedisAuthMode.PASSWORD:
            return RedisPasswordAuth()
        case RedisAuthMode.AZURE_ENTRA:
            client_id = os.environ.get("REDIS_AZURE_CLIENT_ID", "").strip() or None
            return RedisAzureEntraAuth(client_id=client_id)
        case RedisAuthMode.AWS_IAM:
            user_id = os.environ.get("REDIS_AWS_IAM_USER_ID", "").strip()
            group_id = (
                os.environ.get("REDIS_AWS_IAM_REPLICATION_GROUP_ID", "").strip().lower()
            )
            region = (
                os.environ.get("REDIS_AWS_REGION")
                or os.environ.get("AWS_REGION")
                or os.environ.get("AWS_DEFAULT_REGION")
                or ""
            ).strip()
            missing = [
                name
                for name, value in (
                    ("REDIS_AWS_IAM_USER_ID", user_id),
                    ("REDIS_AWS_IAM_REPLICATION_GROUP_ID", group_id),
                    ("REDIS_AWS_REGION", region),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    f"REDIS_AUTH_MODE=aws_iam requires {', '.join(missing)}"
                )
            return RedisAwsIamAuth(
                user_id=user_id, replication_group_id=group_id, region=region
            )


REDIS_AUTH: RedisAuth = _parse_redis_auth()
"""How the Redis client logs in, from ``REDIS_AUTH_MODE`` (default ``password``).

- ``password``: ``RedisPasswordAuth``; credentials, if any, come from the URL.
- ``aws_iam``: ``RedisAwsIamAuth`` from ``REDIS_AWS_IAM_USER_ID``,
  ``REDIS_AWS_IAM_REPLICATION_GROUP_ID`` and ``REDIS_AWS_REGION`` (defaults to
  ``AWS_REGION``, then ``AWS_DEFAULT_REGION``).
- ``azure_entra``: ``RedisAzureEntraAuth`` from ``REDIS_AZURE_CLIENT_ID``
  (optional; DefaultAzureCredential reads ``AZURE_CLIENT_ID`` otherwise).

The IAM modes require a ``rediss://`` URL with no username or password in it.
"""

# Fail at startup when the URL is known up front. A URL read from
# REDIS_URL__ARN is checked again when the client is built.
if not isinstance(REDIS_AUTH, RedisPasswordAuth) and not REDIS_URL__ARN:
    if not REDIS_URL.startswith("rediss://"):
        raise ValueError(
            f"REDIS_AUTH_MODE={REDIS_AUTH.mode} requires TLS: REDIS_URL must use rediss://"
        )
    _redis_url_parts = urlsplit(REDIS_URL)
    if _redis_url_parts.username or _redis_url_parts.password:
        raise ValueError(
            f"REDIS_AUTH_MODE={REDIS_AUTH.mode} logs in with a token: remove the "
            "username and password from REDIS_URL"
        )

TRACECAT__CASE_TRIGGERS_ENABLED = env_bool(
    "TRACECAT__CASE_TRIGGERS_ENABLED", default=True
)
"""Enable case event workflow triggers. Defaults to true.

Set it on the API and the background worker: the API stops writing outbox
rows, and the background worker's dispatcher leaves queued rows in place.
"""

TRACECAT__TABLE_TRIGGER_CHAIN_LIMIT = max(
    1, int(os.environ.get("TRACECAT__TABLE_TRIGGER_CHAIN_LIMIT") or 10)
)
"""Longest trigger chain a table row write still fires triggers for. Defaults to 10.

A write made by a run whose chain already holds this many triggers queues
nothing. Values above the chain's maximum length (10) act as 10.
"""

TRACECAT__TABLE_ROW_AUDIT_ENABLED = env_bool(
    "TRACECAT__TABLE_ROW_AUDIT_ENABLED", default=True
)
"""Record every workspace table row change in ``table_row_change``. Defaults to true.

An operator kill switch: when false, row writes record no history for any
table, whatever the table's own ``audit_enabled`` setting. Set it on every
service that writes table rows (API, executor, MCP server, workers).
"""

TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS = max(
    1, int(os.environ.get("TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS") or 365)
)
"""Days of table row history to keep. Defaults to 365.

History is stored in monthly partitions. The background worker's daily job
drops a month once all of it is older than this, so up to a month more than
this is kept.
"""

TRACECAT__AGENT_USAGE_RETENTION_DAYS = max(
    1, int(os.environ.get("TRACECAT__AGENT_USAGE_RETENTION_DAYS") or 400)
)
"""Days of agent usage (one row per LLM call) to keep. Defaults to 400.

Usage is stored in monthly partitions. The background worker's daily job
drops a month once all of it is older than this, so up to a month more than
this is kept. Session totals in ``agent_session_usage`` are not dropped.
"""

TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_ENABLED = env_bool(
    "TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_ENABLED", default=False
)
"""Prune trigger emission receipts older than the admission horizon plus buffer.

Off by default. While off, the background worker does not register the hourly
retention schedule, and a schedule registered earlier runs as a no-op. Turn it
on only after every trigger-extension writer that inserts receipts rejects
emissions older than the admission horizon. Once pruning has run, pausing it
does not bring deleted receipts back: a writer rolled back to a version without
that age check would admit old emissions as new.
"""

TRACECAT__TRIGGER_EMISSION_RECEIPT_ADMISSION_HORIZON_HOURS = max(
    1,
    int(
        os.environ.get("TRACECAT__TRIGGER_EMISSION_RECEIPT_ADMISSION_HORIZON_HOURS")
        or 24
    ),
)
"""Oldest emission age, in hours, a receipt writer still admits. Defaults to 24.

Trigger-extension writers reject an emission older than this without writing a
receipt, so an outage longer than this drops emissions that were never
attempted. Shorten it before shortening retention, and never lengthen it past
history that has already been pruned.
"""

TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_BUFFER_HOURS = max(
    1,
    int(
        os.environ.get("TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_BUFFER_HOURS") or 6
    ),
)
"""Hours receipts are kept past the admission horizon. Defaults to 6.

Receipts older than the admission horizon plus this buffer (30 hours by
default) are deleted in bounded batches by an hourly background workflow. The
buffer covers clock skew and lets a writer confirm, from the receipt, that an
emission just past the horizon was already delivered.
"""

TRACECAT__CASE_TRIGGER_DISPATCH_CONCURRENCY = max(
    1, int(os.environ.get("TRACECAT__CASE_TRIGGER_DISPATCH_CONCURRENCY") or 8)
)
"""Outbox rows the case trigger dispatcher handles at once. Defaults to 8.

Each row in flight holds up to two database connections on the background
worker, so the dispatcher uses at most twice this many.
"""

TRACECAT__TRIGGER_DISPATCH_BATCHES_IN_FLIGHT = max(
    1, int(os.environ.get("TRACECAT__TRIGGER_DISPATCH_BATCHES_IN_FLIGHT") or 8)
)
"""Trigger outbox batches whose starts run at once. Defaults to 8.

The trigger event dispatcher claims one batch of up to 100 rows at a time and
starts up to 16 targets per batch, so up to 16 times this many starts are in
flight on the background worker. Agent starts stay capped at 16 across all
batches, since each holds a database connection.
"""

TRACECAT__TRIGGERS_INGEST_RATE_LIMIT_PER_MINUTE = max(
    1, int(os.environ.get("TRACECAT__TRIGGERS_INGEST_RATE_LIMIT_PER_MINUTE") or 6000)
)
"""Notifications one event source may deliver per minute. Defaults to 6000.

Past the cap, ingest answers 503 so SNS retries later. It is the loop guard for
a workflow that writes under the prefix it watches.
"""

# === Managed SNS event sources === #
# Matches AWS_REGION_PATTERN in tracecat/secrets/schemas.py and the region part
# of SNS_TOPIC_ARN_PATTERN in tracecat/triggers/schemas.py.
_AWS_REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-[0-9]$")
# Standard SNS topic names allow 1..256 ASCII letters, digits, hyphens, and
# underscores. Requiring 6..64 characters prevents overly broad IAM ARN prefixes
# (such as a single character), leaves room for a generated suffix, and blocks
# ARN wildcards or delimiters (`*`, `:`, `/`).
_MANAGED_SNS_TOPIC_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,63}$")


def _parse_managed_sns_allowed_regions() -> tuple[str, ...]:
    raw_value = os.environ.get("TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", "")
    if not raw_value.strip():
        return ()
    regions: list[str] = []
    for value in raw_value.split(","):
        region = value.strip().lower()
        if not region:
            continue
        if not _AWS_REGION_RE.fullmatch(region):
            raise ValueError(
                "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS contains an invalid AWS "
                f"region: {value.strip()!r}"
            )
        if region not in regions:
            regions.append(region)
    return tuple(regions)


def _parse_managed_sns_topic_prefix() -> str:
    raw_value = os.environ.get("TRACECAT__MANAGED_SNS_TOPIC_PREFIX")
    if raw_value is None or not raw_value.strip():
        return "tracecat-ingest-"
    prefix = raw_value.strip()
    if not _MANAGED_SNS_TOPIC_PREFIX_RE.fullmatch(prefix):
        raise ValueError(
            "TRACECAT__MANAGED_SNS_TOPIC_PREFIX must be 6 to 64 ASCII letters, "
            "digits, hyphens, or underscores starting with a letter or digit "
            f"(got {prefix!r})"
        )
    return prefix


TRACECAT__MANAGED_SNS_ENABLED = env_bool("TRACECAT__MANAGED_SNS_ENABLED", default=False)
"""Enable platform-owned SNS topics for managed object storage event sources.

Defaults to false. Deployment wiring only until runtime provisioning lands.
"""

TRACECAT__MANAGED_SNS_ALLOWED_REGIONS: tuple[str, ...] = (
    _parse_managed_sns_allowed_regions()
)
"""Comma-separated AWS regions where Tracecat may provision managed SNS topics.

Empty (the default) allows no regions. Bring-your-own SNS topics (`aws_sns`) are
unaffected.
"""

TRACECAT__MANAGED_SNS_TOPIC_PREFIX: str = _parse_managed_sns_topic_prefix()
"""Name prefix for platform-owned SNS topics. Defaults to ``tracecat-ingest-``.

Must match the topic ARN prefix granted to the API and background worker IAM role.
"""

TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE: int = int(
    (os.environ.get("TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE") or "").strip()
    or 25
)
"""Maximum managed SNS event sources one workspace may hold at once. Defaults to 25."""
if TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE < 1:
    raise ValueError(
        "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE must be at least 1"
    )

# === File limits === #
# === Case export and import === #
TRACECAT__CASE_TRANSFER_MAX_CASES = int(
    os.environ.get("TRACECAT__CASE_TRANSFER_MAX_CASES") or 100_000
)
"""Most cases one export or import job may hold. A larger export fails instead
of being cut short; split it into several jobs by creation date."""

TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES = int(
    os.environ.get("TRACECAT__CASE_TRANSFER_MAX_BUNDLE_BYTES") or 5 * 1024**3
)
"""Largest case bundle, in bytes, that is written or accepted. The background
worker holds one bundle on local disk while a job runs. A bundle is uploaded
in one request, which S3 caps at 5 GiB."""

TRACECAT__MAX_ATTACHMENT_SIZE_BYTES = int(
    os.environ.get("TRACECAT__MAX_ATTACHMENT_SIZE_BYTES") or 20 * 1024 * 1024
)
"""The maximum size for case attachment files in bytes. Defaults to 20MB."""

TRACECAT__MAX_ATTACHMENT_FILENAME_LENGTH = int(
    os.environ.get("TRACECAT__MAX_ATTACHMENT_FILENAME_LENGTH") or 255
)
"""The maximum length for attachment filenames. Defaults to 255 (Django FileField standard)."""

TRACECAT__MAX_CASE_STORAGE_BYTES = int(
    os.environ.get("TRACECAT__MAX_CASE_STORAGE_BYTES") or 200 * 1024 * 1024
)
"""The maximum total storage per case in bytes. Defaults to 200MB."""

TRACECAT__MAX_ATTACHMENTS_PER_CASE = int(
    os.environ.get("TRACECAT__MAX_ATTACHMENTS_PER_CASE") or 10
)
"""The maximum number of attachments allowed per case. Defaults to 10."""

TRACECAT__MAX_RECORDS_PER_CASE = int(
    os.environ.get("TRACECAT__MAX_RECORDS_PER_CASE") or 50
)
"""The maximum number of entity records allowed per case. Defaults to 50."""

# === File security === #

ALLOWED_ATTACHMENT_EXTENSIONS = ",".join(
    [
        ".pdf",
        ".docx",
        ".xlsx",
        ".pptx",
        ".txt",
        ".csv",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
    ]
)
TRACECAT__ALLOWED_ATTACHMENT_EXTENSIONS = {
    ext.strip()
    for ext in os.environ.get(
        "TRACECAT__ALLOWED_ATTACHMENT_EXTENSIONS", ALLOWED_ATTACHMENT_EXTENSIONS
    ).split(",")
    if ext.strip()
}
"""The allowed extensions for case attachment files."""

ALLOWED_ATTACHMENT_MIME_TYPES = ",".join(
    [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "text/plain",
        "text/csv",
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    ]
)
TRACECAT__ALLOWED_ATTACHMENT_MIME_TYPES = {
    mime_type.strip()
    for mime_type in os.environ.get(
        "TRACECAT__ALLOWED_ATTACHMENT_MIME_TYPES", ALLOWED_ATTACHMENT_MIME_TYPES
    ).split(",")
    if mime_type.strip()
}
"""The allowed MIME types for case attachment files."""

# === Build metadata === #
TRACECAT__BUILD_VERSION = os.environ.get("TRACECAT__BUILD_VERSION") or None
"""Tracecat release tag or build version stamped at image build time."""

TRACECAT__BUILD_COMMIT = os.environ.get("TRACECAT__BUILD_COMMIT") or None
"""Tracecat source commit the image was built from, set as an image build arg."""

TRACECAT__BUILD_TIME = os.environ.get("TRACECAT__BUILD_TIME") or None
"""ISO 8601 time the image was built, set as an image build arg."""

# === Enterprise Edition === #
ENTERPRISE_EDITION = env_bool("ENTERPRISE_EDITION", default=False)
"""Whether the enterprise edition is enabled."""

TRACECAT__EE_MULTI_TENANT = env_bool("TRACECAT__EE_MULTI_TENANT", default=False)
"""Whether multi-tenant features are enabled for Enterprise Edition."""

# === Managed tunnels (Pangolin) === #
TRACECAT__PANGOLIN_ENDPOINT = os.environ.get("TRACECAT__PANGOLIN_ENDPOINT")
"""Pangolin server URL that sites and machine clients connect to, e.g. Pangolin Cloud."""

TRACECAT__PANGOLIN_API_URL = os.environ.get("TRACECAT__PANGOLIN_API_URL")
"""Pangolin Integration API base URL (ending in /v1) used to provision managed tunnels."""

TRACECAT__PANGOLIN_ORG_ID = os.environ.get("TRACECAT__PANGOLIN_ORG_ID")
"""Pangolin organization that holds every managed tunnel's site, client, and resources."""

TRACECAT__PANGOLIN_API_KEY = os.environ.get("TRACECAT__PANGOLIN_API_KEY")
"""Pangolin organization API key. Managed tunnels are disabled when unset."""

TRACECAT__PANGOLIN_API_KEY__ARN = os.environ.get("TRACECAT__PANGOLIN_API_KEY__ARN")
"""AWS Secrets Manager ARN holding the Pangolin API key. Takes precedence over
``TRACECAT__PANGOLIN_API_KEY``. Only the API service reads it."""

# === Tunnel gateways === #
TRACECAT__TUNNEL_GATEWAY_BACKEND = (
    os.environ.get("TRACECAT__TUNNEL_GATEWAY_BACKEND", "none").strip().lower()
)
"""Who runs tunnel gateways: ``kubernetes`` (the API creates one Pangolin gateway
per tunnel), ``server`` (one tunnel server serves every native tunnel), or
``none`` (no gateway, so tunnels cannot be used)."""

TRACECAT__TUNNEL_GATEWAY_NAMESPACE = os.environ.get(
    "TRACECAT__TUNNEL_GATEWAY_NAMESPACE", "tracecat-tunnels"
)
"""Kubernetes namespace that holds tunnel gateway objects."""

TRACECAT__TUNNEL_GATEWAY_IMAGE = os.environ.get(
    "TRACECAT__TUNNEL_GATEWAY_IMAGE",
    f"ghcr.io/tracecathq/tracecat-tunnel-gateway:{__version__}",
)
"""Container image for tunnel gateways created by the ``kubernetes`` backend.

Defaults to this release's version tag. Pin a digest for an immutable image.
"""

TRACECAT__TUNNEL_GATEWAY_BLOCKED_CIDRS = env_networks(
    "TRACECAT__TUNNEL_GATEWAY_BLOCKED_CIDRS"
)
"""Extra CIDRs, such as cluster pod and service ranges, that gateways never dial."""

TRACECAT__TUNNEL_GATEWAY_API_URL = os.environ.get(
    "TRACECAT__TUNNEL_GATEWAY_API_URL", TRACECAT__API_URL
)
"""Tracecat API URL that gateways poll for their policy."""

TRACECAT__TUNNEL_GATEWAY_TUN_RESOURCE = os.environ.get(
    "TRACECAT__TUNNEL_GATEWAY_TUN_RESOURCE", "squat.ai/tun"
)
"""Extended resource that grants a gateway pod ``/dev/net/tun``. Empty disables the request."""

TRACECAT__TUNNEL_GATEWAY_RECONCILE_INTERVAL = float(
    os.environ.get("TRACECAT__TUNNEL_GATEWAY_RECONCILE_INTERVAL") or 60
)
"""Seconds between reconciles of gateway objects against tunnels."""

TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE = (
    os.environ.get("TRACECAT__TUNNEL_GATEWAY_HOST_TEMPLATE")
    or f"tunnel-{{tunnel_id}}.{TRACECAT__TUNNEL_GATEWAY_NAMESPACE}.svc.cluster.local"
)
"""Host executors use to reach a tunnel's gateway. ``{tunnel_id}`` is replaced.

With the ``server`` backend this is the tunnel server's internal host, with no
``{tunnel_id}``, e.g. ``tunnel-server`` on Docker Compose."""

TRACECAT__TUNNEL_GATEWAY_PORT = int(
    os.environ.get("TRACECAT__TUNNEL_GATEWAY_PORT") or 8080
)
"""Port tunnel gateways listen on."""

# === Tunnel server (native tunnels) === #
TRACECAT__TUNNEL_SERVER_KEY = os.environ.get("TRACECAT__TUNNEL_SERVER_KEY") or ""
"""Secret shared with the tunnel server, at least 32 characters. The tunnel
server sends it to the internal tunnel server API, and native tunnel proxy
tokens are signed with a key derived from it. Required with
``TRACECAT__TUNNEL_GATEWAY_BACKEND=server``."""

TRACECAT__TUNNEL_PUBLIC_HOST = (
    os.environ.get("TRACECAT__TUNNEL_PUBLIC_HOST") or ""
).strip()
"""Hostname or IP address that site agents dial to reach the tunnel server.
Required to create native tunnels."""

TRACECAT__TUNNEL_PUBLIC_PORT = int(
    os.environ.get("TRACECAT__TUNNEL_PUBLIC_PORT") or 443
)
"""Port that site agents dial to reach the tunnel server."""
if not 1 <= TRACECAT__TUNNEL_PUBLIC_PORT <= 65535:
    raise ValueError(
        f"TRACECAT__TUNNEL_PUBLIC_PORT is an invalid port: {TRACECAT__TUNNEL_PUBLIC_PORT}"
    )

TRACECAT__TUNNEL_AGENT_IMAGE = (
    os.environ.get("TRACECAT__TUNNEL_AGENT_IMAGE") or ""
).strip()
"""Container image shown in the Docker install command for site agents. When
unset, native tunnels are created without a Docker install command."""

TRACECAT__TUNNEL_ENROLL_CODE_TTL_SECONDS = int(
    os.environ.get("TRACECAT__TUNNEL_ENROLL_CODE_TTL_SECONDS") or 86400
)
"""Seconds an enrollment code for a native tunnel stays valid."""
if TRACECAT__TUNNEL_ENROLL_CODE_TTL_SECONDS <= 0:
    raise ValueError("TRACECAT__TUNNEL_ENROLL_CODE_TTL_SECONDS must be positive")

# === Feature Flags === #
TRACECAT__FEATURE_FLAGS: set[FeatureFlag] = set()
for _flag in os.environ.get("TRACECAT__FEATURE_FLAGS", "").split(","):
    if not (_flag_value := _flag.strip()):
        continue
    try:
        TRACECAT__FEATURE_FLAGS.add(FeatureFlag(_flag_value))
    except ValueError:
        logger.warning(
            "Ignoring unknown feature flag '%s' from TRACECAT__FEATURE_FLAGS",
            _flag_value,
        )
"""Set of enabled feature flags."""

_rls_mode_raw = os.environ.get("TRACECAT__RLS_MODE", RLSMode.OFF.value).strip().lower()
try:
    TRACECAT__RLS_MODE: RLSMode = RLSMode(_rls_mode_raw)
except ValueError:
    logger.warning(
        "Invalid TRACECAT__RLS_MODE '%s'; defaulting to '%s'",
        _rls_mode_raw,
        RLSMode.OFF.value,
    )
    TRACECAT__RLS_MODE = RLSMode.OFF
"""Runtime RLS enforcement mode (off|shadow|enforce)."""


# === Agent config === #
TRACECAT__UNIFIED_AGENT_STREAMING_ENABLED = env_bool(
    "TRACECAT__UNIFIED_AGENT_STREAMING_ENABLED", default=False
)
"""Whether to enable unified streaming for agent execution."""

TRACECAT__AGENT_MAX_TOOLS = int(os.environ.get("TRACECAT__AGENT_MAX_TOOLS") or 128)
"""The maximum number of tools that can be used in an agent."""

TRACECAT__AGENT_MAX_RETRIES = int(os.environ.get("TRACECAT__AGENT_MAX_RETRIES") or 20)
"""The maximum number of retries that can be made per agent run."""

TRACECAT__AGENT_TOOL_OUTPUT_LIMIT = int(
    os.environ.get("TRACECAT__AGENT_TOOL_OUTPUT_LIMIT") or 80_000
)
"""Default character limit for individual tool outputs when truncating context."""

TRACECAT__MODEL_CONTEXT_LIMITS = {
    "gpt-4o-mini": 100_000,
    "gpt-5-mini": 350_000,
    "gpt-5-nano": 350_000,
    "gpt-5": 350_000,
    "claude-sonnet-4-5-20250929": 180_000,
    "claude-haiku-4-5-20251001": 180_000,
    "claude-opus-4-5-20251101": 180_000,
    "anthropic.claude-sonnet-4-5-20250929-v1:0": 180_000,
    "anthropic.claude-haiku-4-5-20251001-v1:0": 180_000,
}
"""Model-specific character limits for agent message history truncation."""

# === Registry Sync === #
TRACECAT__REGISTRY_SYNC_SANDBOX_ENABLED = env_bool(
    "TRACECAT__REGISTRY_SYNC_SANDBOX_ENABLED", default=True
)
"""Enable executor-hosted registry sync via Temporal.

When True (default), registry sync operations run on the ExecutorWorker.
NsJail isolation on that worker is controlled separately by
TRACECAT__EXECUTOR_BACKEND.

When False, uses the existing subprocess approach from the API service.
"""

TRACECAT__REGISTRY_SYNC_CLONE_TIMEOUT = int(
    os.environ.get("TRACECAT__REGISTRY_SYNC_CLONE_TIMEOUT") or 120
)
"""Timeout for Git clone/fetch/checkout during registry sync in seconds."""

TRACECAT__REGISTRY_SYNC_INSTALL_TIMEOUT = int(
    os.environ.get("TRACECAT__REGISTRY_SYNC_INSTALL_TIMEOUT") or 600
)
"""Timeout for package installation during registry sync in seconds. Defaults to 600 (10 min)."""

TRACECAT__REGISTRY_SYNC_DISCOVER_TIMEOUT = int(
    os.environ.get("TRACECAT__REGISTRY_SYNC_DISCOVER_TIMEOUT") or 300
)
"""Timeout for action discovery during registry sync in seconds. Defaults to 300 (5 min)."""

TRACECAT__REGISTRY_SYNC_BUILTIN_USE_INSTALLED_SITE_PACKAGES = env_bool(
    "TRACECAT__REGISTRY_SYNC_BUILTIN_USE_INSTALLED_SITE_PACKAGES", default=True
)
"""Use installed site-packages for builtin registry tarball builds.

When True (default), builtin tracecat_registry sync packages the current
interpreter's installed site-packages into a tarball. This avoids creating
a fresh venv and re-installing dependencies from package indexes at runtime.
"""

TRACECAT__REGISTRY_SYNC_SQUASHFS_ENABLED = env_bool(
    "TRACECAT__REGISTRY_SYNC_SQUASHFS_ENABLED", default=True
)
"""Build SquashFS sidecars for registry tarball venvs when mksquashfs is available."""

TRACECAT__REGISTRY_SYNC_SQUASHFS_PROCESSORS = int(
    os.environ.get("TRACECAT__REGISTRY_SYNC_SQUASHFS_PROCESSORS") or 1
)
"""Number of processors mksquashfs may use for registry SquashFS sidecar builds."""

TRACECAT__REGISTRY_SYNC_SQUASHFS_MEM = (
    os.environ.get("TRACECAT__REGISTRY_SYNC_SQUASHFS_MEM") or "200M"
)
"""Memory budget passed to mksquashfs for registry SquashFS sidecar builds."""

TRACECAT__REGISTRY_SYNC_PREBUILT_ARTIFACTS_DIR = (
    os.environ.get("TRACECAT__REGISTRY_SYNC_PREBUILT_ARTIFACTS_DIR")
    or "/app/.registry-artifacts"
)
"""Root directory for release-built registry artifacts.

Artifacts use the same relative layout as blob storage keys, for example:
platform/tarball-venvs/tracecat_registry/<version>/site-packages.tar.gz
"""

TRACECAT__BUILTIN_REGISTRY_SOURCE_PATH = os.environ.get(
    "TRACECAT__BUILTIN_REGISTRY_SOURCE_PATH", "/app/packages/tracecat-registry"
)
"""Path to the builtin tracecat_registry package source.

In Docker, packages are copied to /app/packages/tracecat-registry.
In development with editable install, falls back to checking relative to the installed package.
"""

TRACECAT__CASE_DURATION_SYNC_STREAM_KEY = (
    os.environ.get("TRACECAT__CASE_DURATION_SYNC_STREAM_KEY") or "case-duration-sync"
)
"""Redis stream of the removed case duration sync queue, deleted at API
startup (``tracecat.cases.durations.legacy_sync_keys``). Remove with the
``case_duration`` table drop."""
