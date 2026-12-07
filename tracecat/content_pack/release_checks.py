"""Release CI checks for the built-in content pack.

Enforces backward-compatibility and safety invariants against the committed
baseline of the last released manifest:

1. SemVer version bump whenever released manifest content changes (and no
   version regressions).
2. Append-only released identities (categories, connections, skills, agents,
   workflows, tables).
3. Additive-only columns on released tables (no removed/renamed/mutated
   columns; newly added columns must remain nullable).
4. No ``mcp.*`` tools in built-in pack skills.
5. No environment overrides in built-in pack workflows, actions, triggers,
   schedules, or subflow invocations.
6. No preset direct actions that derive to a Connection (or require external
   secrets / MCP tools), and empty ``namespaces``, ``mcp_integrations``, and
   ``library_skills`` on built-in presets.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import tracecat_registry.core as registry_core_pkg
import tracecat_registry.integrations as registry_integrations_pkg
import yaml
from pydantic import ValidationError

from tracecat.agent.skill.frontmatter import (
    normalize_skill_markdown,
    parse_skill_markdown,
    split_skill_markdown_frontmatter,
)
from tracecat.content_pack.manifest import (
    MANIFEST_PATH,
    PACK_DIR,
    SKILL_FILENAME,
    SKILLS_DIR,
    ContentPackManifestError,
    validate_manifest,
)
from tracecat.content_pack.snapshot import (
    build_content_pack_snapshot,
    compute_content_pack_sha,
)
from tracecat.content_pack.types import (
    ContentPackManifest,
    OAuthAuth,
    SecretAuth,
    parse_pack_version,
)
from tracecat.exceptions import TracecatExpressionError
from tracecat.expressions.common import ExprContext
from tracecat.expressions.core import extract_expressions
from tracecat.workspace_sync.schemas import AgentPresetResourceSpec

try:
    from yaml import CSafeLoader as _YamlSafeLoader
except ImportError:  # pragma: no cover - libyaml optional fallback
    from yaml import SafeLoader as _YamlSafeLoader

RELEASED_MANIFEST_PATH = PACK_DIR / "released_manifest.yml"
WORKFLOWS_DIR = PACK_DIR / "workflows"
DEFAULT_TEMPLATES_DIR = (
    Path(__file__).resolve().parents[2]
    / "packages"
    / "tracecat-registry"
    / "tracecat_registry"
    / "templates"
)

_SUBFLOW_ACTIONS = frozenset({"core.workflow.execute", "core.workflow.run"})
_MCP_PREFIX = "mcp."


class ReleaseCheckCode(StrEnum):
    """Machine-readable violation codes for content-pack release checks."""

    INVALID_MANIFEST = "invalid_manifest"
    VERSION_REGRESSION = "version_regression"
    VERSION_NOT_BUMPED = "version_not_bumped"
    REMOVED_IDENTITY = "removed_identity"
    DUPLICATE_TABLE_COLUMN = "duplicate_table_column"
    REMOVED_TABLE_COLUMN = "removed_table_column"
    CHANGED_TABLE_COLUMN = "changed_table_column"
    NON_NULLABLE_ADDED_COLUMN = "non_nullable_added_column"
    SKILL_INVALID = "skill_invalid"
    SKILL_MCP_TOOL = "skill_mcp_tool"
    WORKFLOW_INVALID = "workflow_invalid"
    WORKFLOW_ENV_OVERRIDE = "workflow_env_override"
    PRESET_DISALLOWED_FIELD = "preset_disallowed_field"
    PRESET_DIRECT_ACTION_MCP = "preset_direct_action_mcp"
    PRESET_DIRECT_ACTION_CONNECTION = "preset_direct_action_connection"
    PRESET_DIRECT_ACTION_UNOWNED_SECRET = "preset_direct_action_unowned_secret"


@dataclass(frozen=True, slots=True)
class ReleaseCheckViolation:
    """One actionable failure discovered by the release checker."""

    code: ReleaseCheckCode
    subject: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code.value}] {self.subject}: {self.message}"


@dataclass(frozen=True, slots=True)
class ActionMetadata:
    """Static dependency metadata for one registry action (template or UDF)."""

    action_id: str
    namespace: str
    secret_names: frozenset[str] = frozenset()
    oauth_provider_ids: frozenset[str] = frozenset()
    variable_names: frozenset[str] = frozenset()
    step_actions: tuple[str, ...] = ()
    raw_steps: tuple[Mapping[str, Any], ...] = ()
    raw_returns: Any = None


@dataclass(frozen=True, slots=True)
class ActionConnectionDerivation:
    """Connections and unowned credentials derived for an action."""

    connections: frozenset[str]
    unowned_secrets: frozenset[str]
    unowned_oauth_providers: frozenset[str]


def _load_yaml_file(path: Path) -> Any:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_YamlSafeLoader)


def load_manifest_from_path(path: Path) -> ContentPackManifest:
    """Load and parse a ``ContentPackManifest`` YAML file without touching ``SKILLS_DIR``.

    Raises:
        ContentPackManifestError: When the file is missing, invalid YAML, or fails
            schema validation.
    """
    if not path.is_file():
        raise ContentPackManifestError(f"manifest file not found: {path}")
    try:
        raw = _load_yaml_file(path)
        return ContentPackManifest.model_validate(raw)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ContentPackManifestError(f"failed to load {path}: {exc}") from exc


def _extract_declared_secrets(
    secrets_raw: Any,
) -> tuple[frozenset[str], frozenset[str]]:
    secret_names: set[str] = set()
    oauth_providers: set[str] = set()
    if not isinstance(secrets_raw, Sequence) or isinstance(secrets_raw, (str, bytes)):
        return frozenset(), frozenset()
    for entry in secrets_raw:
        if not isinstance(entry, Mapping):
            continue
        match entry:
            case {"type": "oauth", "provider_id": str(provider_id)}:
                if provider_id:
                    oauth_providers.add(provider_id)
            case {"name": str(secret_name)}:
                if secret_name:
                    secret_names.add(secret_name)
            case _:
                continue
    return frozenset(secret_names), frozenset(oauth_providers)


def extract_template_action_metadata(
    raw_template: Mapping[str, Any],
    *,
    parse_expressions: bool = False,
) -> ActionMetadata | None:
    """Extract ``ActionMetadata`` from a parsed registry template YAML mapping."""
    definition = raw_template.get("definition")
    if not isinstance(definition, Mapping):
        return None
    namespace = definition.get("namespace")
    name = definition.get("name")
    if not isinstance(namespace, str) or not isinstance(name, str):
        return None
    if not namespace or not name:
        return None

    secret_names, oauth_providers = _extract_declared_secrets(definition.get("secrets"))
    step_actions: list[str] = []
    raw_steps_list: list[Mapping[str, Any]] = []
    steps = definition.get("steps")
    if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)):
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            raw_steps_list.append(step)
            step_action = step.get("action")
            if isinstance(step_action, str) and step_action:
                step_actions.append(step_action)

    raw_returns = definition.get("returns")
    expr_secrets: set[str] = set()
    expr_vars: set[str] = set()
    if parse_expressions:
        expr_secrets, expr_vars = _extract_template_expressions(
            raw_steps_list, raw_returns
        )

    return ActionMetadata(
        action_id=f"{namespace}.{name}",
        namespace=namespace,
        secret_names=secret_names | expr_secrets,
        oauth_provider_ids=oauth_providers,
        variable_names=frozenset(expr_vars),
        step_actions=tuple(step_actions),
        raw_steps=tuple(raw_steps_list),
        raw_returns=raw_returns,
    )


def _extract_template_expressions(
    raw_steps: Sequence[Mapping[str, Any]],
    raw_returns: Any,
) -> tuple[set[str], set[str]]:
    payload: dict[str, Any] = {"steps": list(raw_steps)}
    if raw_returns is not None:
        payload["returns"] = raw_returns
    try:
        extracted = extract_expressions(payload)
    except (TracecatExpressionError, ValueError):
        return set(), set()
    return (
        set(extracted.get(ExprContext.SECRETS, set())),
        set(extracted.get(ExprContext.VARS, set())),
    )


def load_registry_action_index(
    *,
    templates_dir: Path | None = DEFAULT_TEMPLATES_DIR,
    include_udfs: bool = True,
) -> dict[str, ActionMetadata]:
    """Load static action metadata from registry YAML templates and Python UDFs.

    Template step expressions are parsed on demand inside
    :func:`derive_action_connections` so indexing stays fast.
    """
    index: dict[str, ActionMetadata] = {}

    if include_udfs:
        for pkg in (registry_core_pkg, registry_integrations_pkg):
            for mod_info in pkgutil.walk_packages(
                pkg.__path__, prefix=f"{pkg.__name__}."
            ):
                module = importlib.import_module(mod_info.name)
                for _, obj in inspect.getmembers(module, inspect.isfunction):
                    # `@registry.register` attaches `__tracecat_udf_key` and
                    # `__tracecat_udf_kwargs` dynamically via `setattr()`.
                    udf_key = getattr(obj, "__tracecat_udf_key", None)
                    udf_kwargs = getattr(obj, "__tracecat_udf_kwargs", None)
                    if not isinstance(udf_key, str) or not isinstance(
                        udf_kwargs, Mapping
                    ):
                        continue
                    namespace = udf_kwargs.get("namespace")
                    if not isinstance(namespace, str) or not namespace:
                        namespace = udf_key.rsplit(".", 1)[0]
                    secret_names, oauth_providers = _extract_declared_secrets(
                        udf_kwargs.get("secrets")
                    )
                    index[udf_key] = ActionMetadata(
                        action_id=udf_key,
                        namespace=namespace,
                        secret_names=secret_names,
                        oauth_provider_ids=oauth_providers,
                    )

    if templates_dir is not None and templates_dir.is_dir():
        for path in sorted(templates_dir.rglob("*.yml")):
            raw = _load_yaml_file(path)
            if not isinstance(raw, Mapping):
                continue
            meta = extract_template_action_metadata(raw, parse_expressions=False)
            if meta is not None:
                index[meta.action_id] = meta

    return index


def _connection_ownership_maps(
    manifest: ContentPackManifest,
) -> tuple[
    list[tuple[str, str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
]:
    namespaces: list[tuple[str, str]] = []
    secret_owners: dict[str, set[str]] = {}
    oauth_owners: dict[str, set[str]] = {}
    oauth_secret_owners: dict[str, set[str]] = {}
    variable_owners: dict[str, set[str]] = {}

    for conn in manifest.connections:
        namespaces.append((conn.namespace, conn.id))
        for auth in conn.auth:
            match auth:
                case SecretAuth():
                    secret_owners.setdefault(auth.secret, set()).add(conn.id)
                case OAuthAuth():
                    oauth_owners.setdefault(auth.provider_id, set()).add(conn.id)
                    oauth_secret_owners.setdefault(
                        f"{auth.provider_id}_oauth", set()
                    ).add(conn.id)
        if conn.settings is not None:
            variable_owners.setdefault(conn.settings.variable, set()).add(conn.id)

    return (
        namespaces,
        secret_owners,
        oauth_owners,
        oauth_secret_owners,
        variable_owners,
    )


def derive_action_connections(
    action_id: str,
    manifest: ContentPackManifest,
    action_index: Mapping[str, ActionMetadata],
) -> ActionConnectionDerivation:
    """Derive the Connections (and any unowned secrets) an action depends on.

    Checks:
    1. Action namespace match against any manifest Connection namespace.
    2. Declared ``secrets`` (both custom secrets and OAuth ``provider_id``) on
       templates and Python UDFs.
    3. ``SECRETS.<name>`` and ``VARS.<variable>`` expressions in template steps.
    4. Nested template step actions (recursively, with cycle protection).
    """
    (
        namespaces,
        secret_owners,
        oauth_owners,
        oauth_secret_owners,
        variable_owners,
    ) = _connection_ownership_maps(manifest)

    derived: set[str] = set()
    unowned_secrets: set[str] = set()
    unowned_oauth: set[str] = set()
    visited: set[str] = set()
    stack: list[str] = [action_id]

    while stack:
        current_id = stack.pop()
        if current_id in visited:
            continue
        visited.add(current_id)

        for conn_namespace, conn_id in namespaces:
            if current_id == conn_namespace or current_id.startswith(
                f"{conn_namespace}."
            ):
                derived.add(conn_id)

        meta = action_index.get(current_id)
        if meta is None:
            continue

        expr_secrets: set[str] = set()
        expr_vars: set[str] = set()
        if meta.raw_steps or meta.raw_returns is not None:
            expr_secrets, expr_vars = _extract_template_expressions(
                meta.raw_steps, meta.raw_returns
            )

        for secret_name in meta.secret_names | expr_secrets:
            if secret_name in secret_owners:
                derived.update(secret_owners[secret_name])
            elif secret_name in oauth_secret_owners:
                derived.update(oauth_secret_owners[secret_name])
            else:
                unowned_secrets.add(secret_name)

        for provider_id in meta.oauth_provider_ids:
            if provider_id in oauth_owners:
                derived.update(oauth_owners[provider_id])
            else:
                unowned_oauth.add(provider_id)

        for var_name in meta.variable_names | expr_vars:
            if var_name in variable_owners:
                derived.update(variable_owners[var_name])

        for step_action in meta.step_actions:
            if step_action not in visited:
                stack.append(step_action)

    return ActionConnectionDerivation(
        connections=frozenset(derived),
        unowned_secrets=frozenset(unowned_secrets),
        unowned_oauth_providers=frozenset(unowned_oauth),
    )


def read_baseline_content_sha(path: Path) -> str | None:
    """Extract optional ``# content_sha: <hex>`` baseline digest from a manifest file."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines()[:20]:
        stripped = line.strip()
        if stripped.startswith("# content_sha:"):
            digest = stripped.removeprefix("# content_sha:").strip()
            return digest or None
    return None


def check_version_bump(
    current: ContentPackManifest,
    baseline: ContentPackManifest,
    *,
    current_content_sha: str | None = None,
    baseline_content_sha: str | None = None,
) -> list[ReleaseCheckViolation]:
    """Fail on SemVer regression or content changes without a version bump."""
    violations: list[ReleaseCheckViolation] = []
    try:
        current_ver = parse_pack_version(current.version)
    except ValueError as exc:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.INVALID_MANIFEST,
                subject="manifest",
                message=str(exc),
            )
        )
        return violations
    try:
        baseline_ver = parse_pack_version(baseline.version)
    except ValueError as exc:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.INVALID_MANIFEST,
                subject="baseline",
                message=str(exc),
            )
        )
        return violations

    if current_ver < baseline_ver:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.VERSION_REGRESSION,
                subject="manifest",
                message=(
                    f"Pack version {current.version!r} is lower than released "
                    f"baseline {baseline.version!r}"
                ),
            )
        )
        return violations

    current_body = current.model_dump(mode="json", exclude={"version"})
    baseline_body = baseline.model_dump(mode="json", exclude={"version"})
    if current_ver == baseline_ver and current_body != baseline_body:
        changed_sections = sorted(
            key
            for key in current_body.keys() | baseline_body.keys()
            if current_body.get(key) != baseline_body.get(key)
        )
        sections_text = ", ".join(changed_sections)
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.VERSION_NOT_BUMPED,
                subject="manifest",
                message=(
                    f"Released content changed ({sections_text}) while pack version "
                    f"stayed at {current.version!r}; bump version above "
                    f"baseline {baseline.version!r}"
                ),
            )
        )
    elif current_content_sha is not None and baseline_content_sha is None:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.INVALID_MANIFEST,
                subject="baseline",
                message=(
                    "Released baseline manifest is missing required "
                    "'# content_sha: <sha256>' header "
                    f"(current content_sha is {current_content_sha}). "
                    "Add '# content_sha: <sha256>' to "
                    "tracecat/content_pack/released_manifest.yml using "
                    "compute_content_pack_sha(load_manifest())."
                ),
            )
        )
    elif (
        current_ver == baseline_ver
        and current_content_sha is not None
        and baseline_content_sha is not None
        and current_content_sha != baseline_content_sha
    ):
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.VERSION_NOT_BUMPED,
                subject="manifest",
                message=(
                    f"Packaged skill/workflow content digest changed "
                    f"({baseline_content_sha[:12]} -> {current_content_sha[:12]}) "
                    f"while pack version stayed at {current.version!r}; bump "
                    f"version above baseline {baseline.version!r} (or refresh "
                    "'# content_sha:' in released_manifest.yml when updating "
                    "the unreleased baseline)."
                ),
            )
        )
    return violations


def check_identities_append_only(
    current: ContentPackManifest,
    baseline: ContentPackManifest,
) -> list[ReleaseCheckViolation]:
    """Fail if any released identity was removed or renamed."""
    violations: list[ReleaseCheckViolation] = []
    identity_groups: tuple[tuple[str, set[str], set[str]], ...] = (
        (
            "category",
            {item.id for item in baseline.categories},
            {item.id for item in current.categories},
        ),
        (
            "connection",
            {item.id for item in baseline.connections},
            {item.id for item in current.connections},
        ),
        (
            "skill",
            {item.slug for item in baseline.skills},
            {item.slug for item in current.skills},
        ),
        (
            "agent",
            {item.slug for item in baseline.agents},
            {item.slug for item in current.agents},
        ),
        (
            "workflow",
            {item.alias for item in baseline.workflows},
            {item.alias for item in current.workflows},
        ),
        (
            "table",
            {item.name for item in baseline.tables},
            {item.name for item in current.tables},
        ),
    )

    for kind, baseline_ids, current_ids in identity_groups:
        for missing in sorted(baseline_ids - current_ids):
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.REMOVED_IDENTITY,
                    subject=f"{kind}:{missing}",
                    message=(
                        f"Released {kind} identity {missing!r} was removed or renamed; "
                        "released identities are append-only"
                    ),
                )
            )
    return violations


def check_tables_additive_only(
    current: ContentPackManifest,
    baseline: ContentPackManifest,
) -> list[ReleaseCheckViolation]:
    """Fail if a released table drops or mutates a column, or adds non-nullable columns."""
    violations: list[ReleaseCheckViolation] = []
    current_tables = {table.name: table for table in current.tables}

    for table in current.tables:
        seen_cols: set[str] = set()
        for col in table.columns:
            if col.name in seen_cols:
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.DUPLICATE_TABLE_COLUMN,
                        subject=f"table:{table.name}",
                        message=f"Duplicate column {col.name!r} on table {table.name!r}",
                    )
                )
            seen_cols.add(col.name)

    for base_table in baseline.tables:
        cur_table = current_tables.get(base_table.name)
        if cur_table is None:
            # Removal is already reported by `check_identities_append_only`.
            continue
        cur_cols = {col.name: col for col in cur_table.columns}
        base_col_names = {col.name for col in base_table.columns}

        for base_col in base_table.columns:
            cur_col = cur_cols.get(base_col.name)
            if cur_col is None:
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.REMOVED_TABLE_COLUMN,
                        subject=f"table:{base_table.name}",
                        message=(
                            f"Column {base_col.name!r} was removed or renamed on "
                            f"released table {base_table.name!r}"
                        ),
                    )
                )
                continue
            base_dump = base_col.model_dump(mode="json")
            cur_dump = cur_col.model_dump(mode="json")
            if base_dump != cur_dump:
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.CHANGED_TABLE_COLUMN,
                        subject=f"table:{base_table.name}",
                        message=(
                            f"Column {base_col.name!r} on released table "
                            f"{base_table.name!r} changed from {base_dump} to {cur_dump}; "
                            "released table columns are immutable"
                        ),
                    )
                )

        for cur_col in cur_table.columns:
            if cur_col.name in base_col_names:
                continue
            cur_dump = cur_col.model_dump(mode="json")
            if cur_dump.get("nullable") is False:
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.NON_NULLABLE_ADDED_COLUMN,
                        subject=f"table:{base_table.name}",
                        message=(
                            f"New column {cur_col.name!r} added to released table "
                            f"{base_table.name!r} must be nullable"
                        ),
                    )
                )

    return violations


def _raw_frontmatter_tools(markdown: str) -> list[str]:
    normalized = normalize_skill_markdown(markdown)
    parts = split_skill_markdown_frontmatter(normalized)
    if parts is None:
        return []
    frontmatter_yaml, _ = parts
    try:
        loaded = yaml.load(frontmatter_yaml, Loader=_YamlSafeLoader)
    except yaml.YAMLError:
        return []
    if not isinstance(loaded, Mapping):
        return []
    metadata = loaded.get("metadata")
    if not isinstance(metadata, Mapping):
        return []
    tools = metadata.get("tools")
    if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes)):
        return []
    return [item.strip() for item in tools if isinstance(item, str) and item.strip()]


def check_skill_tools(
    manifest: ContentPackManifest,
    *,
    skills_dir: Path | None = None,
    skill_markdowns: Mapping[str, str] | None = None,
) -> list[ReleaseCheckViolation]:
    """Fail if any pack skill declares an ``mcp.*`` tool or has invalid frontmatter."""
    if skills_dir is None and skill_markdowns is None:
        return []

    violations: list[ReleaseCheckViolation] = []
    for skill in manifest.skills:
        subject = f"skill:{skill.slug}"
        markdown: str | None = None
        if skill_markdowns is not None and skill.slug in skill_markdowns:
            markdown = skill_markdowns[skill.slug]
        elif skills_dir is not None:
            path = skills_dir / skill.slug / SKILL_FILENAME
            if not path.is_file():
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.SKILL_INVALID,
                        subject=subject,
                        message=f"Missing {SKILL_FILENAME} at {path}",
                    )
                )
                continue
            markdown = path.read_text(encoding="utf-8")
        else:
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.SKILL_INVALID,
                    subject=subject,
                    message=f"Missing {SKILL_FILENAME} content for skill {skill.slug!r}",
                )
            )
            continue

        try:
            frontmatter = parse_skill_markdown(markdown)
        except (yaml.YAMLError, ValidationError) as exc:
            mcp_raw = [
                tool
                for tool in _raw_frontmatter_tools(markdown)
                if tool.lower().startswith(_MCP_PREFIX)
            ]
            if mcp_raw:
                for tool_id in mcp_raw:
                    violations.append(
                        ReleaseCheckViolation(
                            code=ReleaseCheckCode.SKILL_MCP_TOOL,
                            subject=subject,
                            message=(
                                f"Pack skill {skill.slug!r} declares disallowed MCP "
                                f"tool {tool_id!r}; pack skills may only use registry tools"
                            ),
                        )
                    )
            else:
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.SKILL_INVALID,
                        subject=subject,
                        message=f"Invalid {SKILL_FILENAME}: {exc}",
                    )
                )
            continue

        if frontmatter is None:
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.SKILL_INVALID,
                    subject=subject,
                    message=f"{SKILL_FILENAME} has no YAML frontmatter",
                )
            )
            continue

        if frontmatter.name != skill.slug:
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.SKILL_INVALID,
                    subject=subject,
                    message=(
                        f"{SKILL_FILENAME} frontmatter name {frontmatter.name!r} "
                        f"does not match skill slug {skill.slug!r}"
                    ),
                )
            )

        for tool in frontmatter.metadata.tools:
            tool_id = str(tool)
            if tool_id.lower().startswith(_MCP_PREFIX):
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.SKILL_MCP_TOOL,
                        subject=subject,
                        message=(
                            f"Pack skill {skill.slug!r} declares disallowed MCP "
                            f"tool {tool_id!r}; pack skills may only use registry tools"
                        ),
                    )
                )

    return violations


def _check_single_workflow_env_overrides(
    label: str,
    raw_workflow: Mapping[str, Any],
) -> list[ReleaseCheckViolation]:
    violations: list[ReleaseCheckViolation] = []
    subject = f"workflow:{label}"

    def _flag(location: str, value: Any) -> None:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.WORKFLOW_ENV_OVERRIDE,
                subject=subject,
                message=(
                    f"Workflow {label!r} sets disallowed environment override "
                    f"at {location}={value!r}; built-in workflows must inherit "
                    "the run environment"
                ),
            )
        )

    def _inspect_scope(scope: Mapping[str, Any], prefix: str) -> None:
        if scope.get("environment") is not None:
            _flag(f"{prefix}environment", scope["environment"])

        config = scope.get("config")
        if isinstance(config, Mapping) and config.get("environment") is not None:
            _flag(f"{prefix}config.environment", config["environment"])

        actions = scope.get("actions")
        if isinstance(actions, Sequence) and not isinstance(actions, (str, bytes)):
            for idx, action in enumerate(actions):
                if not isinstance(action, Mapping):
                    continue
                ref = action.get("ref")
                action_label = (
                    ref if isinstance(ref, str) and ref else f"actions[{idx}]"
                )
                if action.get("environment") is not None:
                    _flag(
                        f"{prefix}actions.{action_label}.environment",
                        action["environment"],
                    )
                action_type = action.get("action")
                args = action.get("args")
                if (
                    isinstance(action_type, str)
                    and action_type in _SUBFLOW_ACTIONS
                    and isinstance(args, Mapping)
                    and args.get("environment") is not None
                ):
                    _flag(
                        f"{prefix}actions.{action_label}.args.environment",
                        args["environment"],
                    )

        for list_key in ("triggers", "schedules"):
            entries = scope.get(list_key)
            if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
                continue
            for idx, entry in enumerate(entries):
                if not isinstance(entry, Mapping):
                    continue
                entry_ref = entry.get("ref") or entry.get("name")
                entry_label = (
                    entry_ref
                    if isinstance(entry_ref, str) and entry_ref
                    else f"{list_key}[{idx}]"
                )
                if entry.get("environment") is not None:
                    _flag(
                        f"{prefix}{list_key}.{entry_label}.environment",
                        entry["environment"],
                    )
                entry_args = entry.get("args")
                if (
                    isinstance(entry_args, Mapping)
                    and entry_args.get("environment") is not None
                ):
                    _flag(
                        f"{prefix}{list_key}.{entry_label}.args.environment",
                        entry_args["environment"],
                    )

    _inspect_scope(raw_workflow, prefix="")
    definition = raw_workflow.get("definition")
    if isinstance(definition, Mapping):
        _inspect_scope(definition, prefix="definition.")

    return violations


def check_workflow_environment_overrides(
    manifest: ContentPackManifest,
    *,
    workflows_dir: Path | None = None,
    workflow_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[ReleaseCheckViolation]:
    """Fail if any pack workflow (or any of its actions/triggers) overrides environment.

    Inspects:
    - Inline workflow definition fields on ``manifest.workflows`` (if present in
      the manifest schema).
    - Explicit ``workflow_definitions`` passed by the caller or tests.
    - All ``*.yml`` / ``*.yaml`` files under ``workflows_dir`` (plus any explicit
      ``path``/``file`` references on manifest workflow entries).
    """
    violations: list[ReleaseCheckViolation] = []
    seen_paths: set[Path] = set()

    def _load_workflow_file(path: Path, label: str) -> None:
        resolved = path.resolve()
        if resolved in seen_paths:
            return
        seen_paths.add(resolved)
        if not path.is_file():
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.WORKFLOW_INVALID,
                    subject=f"workflow:{label}",
                    message=f"Workflow file not found: {path}",
                )
            )
            return
        try:
            raw = _load_yaml_file(path)
        except (OSError, yaml.YAMLError) as exc:
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.WORKFLOW_INVALID,
                    subject=f"workflow:{label}",
                    message=f"Invalid workflow YAML at {path}: {exc}",
                )
            )
            return
        if not isinstance(raw, Mapping):
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.WORKFLOW_INVALID,
                    subject=f"workflow:{label}",
                    message=f"Workflow YAML at {path} must be a mapping",
                )
            )
            return
        violations.extend(_check_single_workflow_env_overrides(label, raw))

    for workflow in manifest.workflows:
        dumped = workflow.model_dump(mode="json")
        violations.extend(_check_single_workflow_env_overrides(workflow.alias, dumped))
        for path_key in ("file", "path"):
            raw_rel = dumped.get(path_key)
            if isinstance(raw_rel, str) and raw_rel:
                base_dir = workflows_dir if workflows_dir is not None else PACK_DIR
                candidate = Path(raw_rel)
                if not candidate.is_absolute():
                    candidate = base_dir / candidate
                _load_workflow_file(candidate, workflow.alias)

    if workflows_dir is not None and workflows_dir.is_dir():
        yaml_files = sorted(
            {
                *workflows_dir.rglob("*.yml"),
                *workflows_dir.rglob("*.yaml"),
            }
        )
        for path in yaml_files:
            label = path.stem
            if label == "workflow" and path.parent != workflows_dir:
                label = path.parent.name
            _load_workflow_file(path, label)

    if workflow_definitions is not None:
        for label, raw_wf in sorted(workflow_definitions.items()):
            violations.extend(_check_single_workflow_env_overrides(label, raw_wf))

    return violations


def check_preset_direct_actions(
    manifest: ContentPackManifest,
    *,
    action_index: Mapping[str, ActionMetadata],
    preset_specs: Sequence[AgentPresetResourceSpec] | None = None,
) -> list[ReleaseCheckViolation]:
    """Fail if any built-in preset sets disallowed fields or connection-bearing actions.

    Enforces Round 4–5 item 1:
    - Built-in presets must have empty ``namespaces``, ``mcp_integrations``, and
      ``library_skills``.
    - Direct ``actions`` on built-in presets are allowed only when each derives
      to zero Connections (and requires no MCP tools or external secrets).
    """
    violations: list[ReleaseCheckViolation] = []
    actions_by_preset: dict[str, list[str]] = {}

    def _record_actions(slug: str, actions: Any) -> None:
        if not isinstance(actions, Sequence) or isinstance(actions, (str, bytes)):
            return
        bucket = actions_by_preset.setdefault(slug, [])
        for item in actions:
            if isinstance(item, str) and item and item not in bucket:
                bucket.append(item)

    def _check_empty_field(slug: str, field_name: str, value: Any) -> None:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            if len(value) > 0:
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.PRESET_DISALLOWED_FIELD,
                        subject=f"agent:{slug}",
                        message=(
                            f"Built-in preset {slug!r} must have empty "
                            f"{field_name!r} (got {list(value)!r})"
                        ),
                    )
                )

    for agent in manifest.agents:
        dumped = agent.model_dump(mode="json")
        for field_name in ("namespaces", "mcp_integrations", "library_skills"):
            _check_empty_field(agent.slug, field_name, dumped.get(field_name))
        _record_actions(agent.slug, dumped.get("actions"))

    if preset_specs is not None:
        for spec in preset_specs:
            _check_empty_field(spec.slug, "namespaces", spec.namespaces)
            _check_empty_field(spec.slug, "mcp_integrations", spec.mcp_integrations)
            _record_actions(spec.slug, spec.actions)

    for slug in sorted(actions_by_preset):
        subject = f"agent:{slug}"
        for action_id in actions_by_preset[slug]:
            if action_id.lower().startswith(_MCP_PREFIX):
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.PRESET_DIRECT_ACTION_MCP,
                        subject=subject,
                        message=(
                            f"Preset {slug!r} direct action {action_id!r} is an "
                            "MCP tool; MCP tools are disallowed in built-in presets"
                        ),
                    )
                )
                continue

            derivation = derive_action_connections(action_id, manifest, action_index)
            if derivation.connections:
                conns = ", ".join(sorted(derivation.connections))
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.PRESET_DIRECT_ACTION_CONNECTION,
                        subject=subject,
                        message=(
                            f"Preset {slug!r} direct action {action_id!r} derives to "
                            f"connection(s) [{conns}]; vendor tools must be bound "
                            "through skills"
                        ),
                    )
                )
            if derivation.unowned_secrets or derivation.unowned_oauth_providers:
                parts: list[str] = []
                if derivation.unowned_secrets:
                    parts.append(f"secrets={sorted(derivation.unowned_secrets)!r}")
                if derivation.unowned_oauth_providers:
                    parts.append(
                        f"oauth={sorted(derivation.unowned_oauth_providers)!r}"
                    )
                violations.append(
                    ReleaseCheckViolation(
                        code=ReleaseCheckCode.PRESET_DIRECT_ACTION_UNOWNED_SECRET,
                        subject=subject,
                        message=(
                            f"Preset {slug!r} direct action {action_id!r} requires "
                            f"external credentials ({', '.join(parts)}); direct preset "
                            "actions must derive to zero connections and require no "
                            "external credentials"
                        ),
                    )
                )

    return violations


def check_content_pack_release(
    current: ContentPackManifest,
    baseline: ContentPackManifest,
    *,
    skills_dir: Path | None = None,
    skill_markdowns: Mapping[str, str] | None = None,
    workflows_dir: Path | None = None,
    workflow_definitions: Mapping[str, Mapping[str, Any]] | None = None,
    preset_specs: Sequence[AgentPresetResourceSpec] | None = None,
    action_index: Mapping[str, ActionMetadata] | None = None,
    validate_current_manifest: bool = True,
    current_content_sha: str | None = None,
    baseline_content_sha: str | None = None,
) -> list[ReleaseCheckViolation]:
    """Run all built-in content pack release checks and return every violation."""
    violations: list[ReleaseCheckViolation] = []

    if validate_current_manifest:
        try:
            validate_manifest(current, check_skills=False, check_workflows=False)
        except ContentPackManifestError as exc:
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.INVALID_MANIFEST,
                    subject="manifest",
                    message=str(exc),
                )
            )

    violations.extend(
        check_version_bump(
            current,
            baseline,
            current_content_sha=current_content_sha,
            baseline_content_sha=baseline_content_sha,
        )
    )
    violations.extend(check_identities_append_only(current, baseline))
    violations.extend(check_tables_additive_only(current, baseline))
    violations.extend(
        check_skill_tools(
            current,
            skills_dir=skills_dir,
            skill_markdowns=skill_markdowns,
        )
    )
    violations.extend(
        check_workflow_environment_overrides(
            current,
            workflows_dir=workflows_dir,
            workflow_definitions=workflow_definitions,
        )
    )
    violations.extend(
        check_preset_direct_actions(
            current,
            action_index=action_index if action_index is not None else {},
            preset_specs=preset_specs,
        )
    )
    return violations


def check_shipped_content_pack(
    *,
    manifest_path: Path = MANIFEST_PATH,
    baseline_path: Path = RELEASED_MANIFEST_PATH,
    skills_dir: Path = SKILLS_DIR,
    workflows_dir: Path = WORKFLOWS_DIR,
    templates_dir: Path | None = DEFAULT_TEMPLATES_DIR,
    include_udfs: bool = True,
) -> tuple[
    ContentPackManifest | None, ContentPackManifest | None, list[ReleaseCheckViolation]
]:
    """Run all release checks against the content pack files on disk."""
    violations: list[ReleaseCheckViolation] = []
    current: ContentPackManifest | None = None
    baseline: ContentPackManifest | None = None

    try:
        current = load_manifest_from_path(manifest_path)
    except ContentPackManifestError as exc:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.INVALID_MANIFEST,
                subject="manifest",
                message=str(exc),
            )
        )

    try:
        baseline = load_manifest_from_path(baseline_path)
    except ContentPackManifestError as exc:
        violations.append(
            ReleaseCheckViolation(
                code=ReleaseCheckCode.INVALID_MANIFEST,
                subject="baseline",
                message=str(exc),
            )
        )

    if current is None or baseline is None:
        return current, baseline, violations

    preset_specs: list[AgentPresetResourceSpec] | None = None
    current_content_sha: str | None = None
    baseline_content_sha: str | None = None
    validated_current_manifest = False
    if (
        skills_dir.resolve() == SKILLS_DIR.resolve()
        and workflows_dir.resolve() == WORKFLOWS_DIR.resolve()
    ):
        baseline_content_sha = read_baseline_content_sha(baseline_path)
        try:
            validate_manifest(current, check_skills=True, check_workflows=True)
            validated_current_manifest = True
            snapshot, current_content_sha = build_content_pack_snapshot(current)
            preset_specs = list(snapshot.spec.agent_presets.values())
        except ContentPackManifestError as exc:
            validated_current_manifest = True
            preset_specs = None
            violations.append(
                ReleaseCheckViolation(
                    code=ReleaseCheckCode.INVALID_MANIFEST,
                    subject="manifest",
                    message=str(exc),
                )
            )
            try:
                current_content_sha = compute_content_pack_sha(current)
            except OSError:
                current_content_sha = None

    action_index = load_registry_action_index(
        templates_dir=templates_dir,
        include_udfs=include_udfs,
    )
    violations.extend(
        check_content_pack_release(
            current,
            baseline,
            skills_dir=skills_dir,
            workflows_dir=workflows_dir,
            preset_specs=preset_specs,
            action_index=action_index,
            validate_current_manifest=not validated_current_manifest,
            current_content_sha=current_content_sha,
            baseline_content_sha=baseline_content_sha,
        )
    )
    return current, baseline, violations
