"""Static workflow and action dependency extraction for the built-in content pack.

Derives required Connections from:
- Action namespaces (``tools.<vendor>.*``)
- ``SECRETS.<name>`` references mapped to their owning Connection
- Registry template steps and Python registry action secret declarations
- Literal ``core.workflow.execute`` child workflows (recursively)

Checked in both directions by ``tests/unit/test_content_pack_release.py``:
- Drift between derived dependencies and committed ``requires``
- Derived-but-undeclared connections (unless waived with a reason)
- Declared-but-not-derived connections (unless marked in ``extra_requires``)
- Unknown or ambiguous ``SECRETS.<name>`` ownership
- Child workflow cycles
- Dynamic ``core.workflow.execute`` targets (unless overridden)
- Conditional-only (``run_if``) connection dependencies (unless overridden)
- Environment overrides in built-in workflows or their actions
"""

from __future__ import annotations

import functools
import importlib
import pkgutil
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import tracecat_registry
import yaml
from pydantic import ValidationError

from tracecat.content_pack.manifest import load_workflow_spec
from tracecat.content_pack.types import (
    ContentPackManifest,
    ContentPackWorkflow,
    NamedSecret,
    OAuthAuth,
    PackageModule,
    RegistryTemplateSummary,
    SecretAuth,
    TemplateDefinitionSpec,
    TemplateFileSpec,
    UdfMetadata,
    WorkflowDependencyDiagnostic,
    WorkflowDependencyErrorCode,
)
from tracecat.dsl.common import DSLInput, edge_components_from_dep
from tracecat.dsl.enums import PlatformAction
from tracecat.exceptions import TracecatExpressionError
from tracecat.expressions.common import ExprContext
from tracecat.expressions.core import extract_expressions
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.workspace_sync.schemas import WorkflowResourceSpec

_SECRET_REF_RE = re.compile(r"\bSECRETS\.([A-Za-z_][A-Za-z0-9_-]*)\b")
_EXPR_MARKER = "${{"
_PLATFORM_ACTION_NAMES: frozenset[str] = frozenset(
    action.value for action in PlatformAction
)


_REQUIRES_MISMATCH_CODES = frozenset(
    {
        WorkflowDependencyErrorCode.UNDECLARED_CONNECTION,
        WorkflowDependencyErrorCode.NOT_DERIVED_CONNECTION,
        WorkflowDependencyErrorCode.STALE_WAIVER,
    }
)


def _record_error(
    diagnostics: list[WorkflowDependencyDiagnostic],
    code: WorkflowDependencyErrorCode,
    message: str,
) -> None:
    diagnostics.append(WorkflowDependencyDiagnostic(code=code, message=message))


def _extract_udf_metadata(obj: object) -> UdfMetadata | None:
    """Extract registry UDF metadata when ``obj`` is a registered Python action.

    ``tracecat_registry._internal.registry`` attaches unmangled
    ``__tracecat_udf*`` attributes via ``setattr``; Python name-mangles
    leading double-underscore attributes inside a ``Protocol`` class body, so
    ``getattr`` is required at this boundary.
    """
    if not getattr(obj, "__tracecat_udf", False):
        return None
    action_key = getattr(obj, "__tracecat_udf_key", None)
    if not isinstance(action_key, str):
        return None
    udf_kwargs = getattr(obj, "__tracecat_udf_kwargs", None)
    raw_secrets = udf_kwargs.get("secrets") if isinstance(udf_kwargs, Mapping) else None
    names: set[str] = set()
    if isinstance(raw_secrets, Sequence) and not isinstance(raw_secrets, str | bytes):
        for secret in raw_secrets:
            if isinstance(secret, Mapping):
                if secret.get("optional") or secret.get("type") == "oauth":
                    continue
                secret_name = secret.get("name")
                if isinstance(secret_name, str) and secret_name:
                    names.add(secret_name)
            elif isinstance(secret, NamedSecret) and secret.name:
                names.add(str(secret.name))
    return UdfMetadata(action_key=action_key, secret_names=frozenset(names))


def parse_registry_template(
    definition: TemplateDefinitionSpec,
) -> RegistryTemplateSummary:
    """Extract declared/referenced secrets and step action names from a template."""
    raw_secrets = definition.secrets or ()
    raw_steps = definition.steps or ()
    required_secrets: set[str] = set()
    optional_secrets: set[str] = set()
    optional_oauth_secrets: set[str] = set()
    oauth_provider_ids: set[str] = set()
    for entry in raw_secrets:
        if isinstance(entry, Mapping):
            if entry.get("type") == "oauth":
                provider_id = entry.get("provider_id")
                if isinstance(provider_id, str) and provider_id:
                    oauth_provider_ids.add(provider_id)
                    oauth_secret = f"{provider_id}_oauth"
                    if entry.get("optional") is True:
                        optional_oauth_secrets.add(oauth_secret)
                    else:
                        required_secrets.add(oauth_secret)
                continue
            secret_name = entry.get("name")
            if isinstance(secret_name, str):
                if entry.get("optional") is True:
                    optional_secrets.add(secret_name)
                else:
                    required_secrets.add(secret_name)
    expr_secrets = _extract_secret_refs(raw_steps) | _extract_secret_refs(
        definition.returns
    )
    optional_owned = (optional_secrets - required_secrets) | optional_oauth_secrets
    step_actions = tuple(
        step["action"]
        for step in raw_steps
        if isinstance(step, Mapping) and isinstance(step.get("action"), str)
    )
    return RegistryTemplateSummary(
        secrets=frozenset(required_secrets | (expr_secrets - optional_owned)),
        oauth_provider_ids=frozenset(oauth_provider_ids),
        step_actions=step_actions,
    )


@dataclass(frozen=True, slots=True)
class RegistryCatalog:
    """Loaded registry template definitions and Python action secret declarations."""

    templates: Mapping[str, RegistryTemplateSummary]
    action_secrets: Mapping[str, frozenset[str]]
    known_actions: frozenset[str] = frozenset()


@dataclass(slots=True)
class WorkflowDependencyReport:
    """Derived dependencies and validation diagnostics for one built-in workflow."""

    alias: str
    derived_unconditional: set[str] = field(default_factory=set)
    derived_conditional: set[str] = field(default_factory=set)
    expected_requires: list[str] = field(default_factory=list)
    diagnostics: list[WorkflowDependencyDiagnostic] = field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        return [diagnostic.message for diagnostic in self.diagnostics]

    def add_error(self, code: WorkflowDependencyErrorCode, message: str) -> None:
        self.diagnostics.append(
            WorkflowDependencyDiagnostic(code=code, message=message)
        )

    @property
    def derived_all(self) -> set[str]:
        return self.derived_unconditional | self.derived_conditional


def _default_templates_dir() -> Path:
    return Path(tracecat_registry.__file__).resolve().parent / "templates"


@functools.cache
def load_registry_catalog(templates_dir: Path | None = None) -> RegistryCatalog:
    """Load registry YAML templates and Python action secret declarations."""
    root = templates_dir or _default_templates_dir()
    templates: dict[str, RegistryTemplateSummary] = {}
    if root.is_dir():
        for path in sorted(root.rglob("*.yml")):
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                continue
            try:
                parsed = TemplateFileSpec.model_validate(loaded)
            except ValidationError:
                continue
            defn = parsed.definition
            templates[f"{defn.namespace}.{defn.name}"] = parse_registry_template(defn)

    action_secrets: dict[str, frozenset[str]] = {}
    known_actions: set[str] = set()
    # Import core & integrations so every registered Python action and its
    # secret declarations are visible. Propagate import errors rather than
    # swallowing them so CI fails if a registry module cannot load.
    for pkg_name in (
        "tracecat_registry.core",
        "tracecat_registry.integrations",
    ):
        pkg = importlib.import_module(pkg_name)
        if not isinstance(pkg, PackageModule) or not pkg.__path__:
            continue
        for modinfo in pkgutil.walk_packages(pkg.__path__, prefix=f"{pkg_name}."):
            module = importlib.import_module(modinfo.name)
            for obj in vars(module).values():
                metadata = _extract_udf_metadata(obj)
                if metadata is None:
                    continue
                known_actions.add(metadata.action_key)
                if metadata.secret_names:
                    action_secrets[metadata.action_key] = metadata.secret_names

    return RegistryCatalog(
        templates=templates,
        action_secrets=action_secrets,
        known_actions=frozenset(known_actions),
    )


def _secret_owners(manifest: ContentPackManifest) -> dict[str, list[str]]:
    """Map each secret name to the Connection IDs that declare it."""
    owners: dict[str, list[str]] = {}
    for connection in manifest.connections:
        for auth in connection.auth:
            if isinstance(auth, SecretAuth):
                secret_name = auth.secret
            elif isinstance(auth, OAuthAuth):
                secret_name = f"{auth.provider_id}_oauth"
            else:
                continue
            owners.setdefault(secret_name, [])
            if connection.id not in owners[secret_name]:
                owners[secret_name].append(connection.id)
    return owners


def _connection_for_action_namespace(
    action_name: str, manifest: ContentPackManifest
) -> str | None:
    """Match ``action_name`` against ``connection.namespace`` (longest prefix wins)."""
    best: tuple[int, str] | None = None
    for connection in manifest.connections:
        prefix = f"{connection.namespace}."
        if action_name.startswith(prefix):
            candidate = (len(prefix), connection.id)
            if best is None or candidate[0] > best[0]:
                best = candidate
    return best[1] if best is not None else None


def _iter_strings(value: object) -> Sequence[str]:
    strings: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, str):
            strings.append(node)
        elif isinstance(node, Mapping):
            for item in node.values():
                _walk(item)
        elif isinstance(node, list | tuple | set | frozenset):
            for item in node:
                _walk(item)

    _walk(value)
    return strings


def _extract_secret_refs(value: object) -> set[str]:
    refs: set[str] = set()
    for text in _iter_strings(value):
        if "SECRETS." in text:
            refs.update(_SECRET_REF_RE.findall(text))
    return refs


def _resolve_secret_connections(
    secret_names: set[str],
    owners: Mapping[str, list[str]],
    *,
    context: str,
    diagnostics: list[WorkflowDependencyDiagnostic],
    known_connections: set[str] | None = None,
    deferred_secret_refs: list[tuple[str, str]] | None = None,
) -> set[str]:
    resolved: set[str] = set()
    known = known_connections if known_connections is not None else set()
    for secret_name in sorted(secret_names):
        matched = owners.get(secret_name, [])
        if not matched:
            _record_error(
                diagnostics,
                WorkflowDependencyErrorCode.UNOWNED_SECRET,
                f"{context}: secret 'SECRETS.{secret_name}' has no owning connection in manifest",
            )
        elif len(matched) == 1:
            resolved.add(matched[0])
            known.add(matched[0])

    for secret_name in sorted(secret_names):
        matched = owners.get(secret_name, [])
        if len(matched) > 1 and not set(matched).intersection(known):
            if deferred_secret_refs is not None:
                deferred_secret_refs.append((secret_name, context))
                continue
            joined = ", ".join(sorted(matched))
            _record_error(
                diagnostics,
                WorkflowDependencyErrorCode.AMBIGUOUS_SECRET,
                f"{context}: secret 'SECRETS.{secret_name}' has ambiguous ownership ({joined})",
            )
    return resolved


def derive_action_connections(
    action_name: str,
    manifest: ContentPackManifest,
    *,
    catalog: RegistryCatalog | None = None,
    errors: list[str] | None = None,
    diagnostics: list[WorkflowDependencyDiagnostic] | None = None,
    context: str | None = None,
    known_connections: set[str] | None = None,
    deferred_secret_refs: list[tuple[str, str]] | None = None,
) -> set[str]:
    """Derive all Connection IDs required by a single registry action or template."""
    reg = catalog or load_registry_catalog()
    owners = _secret_owners(manifest)
    diag_sink = diagnostics if diagnostics is not None else []
    diag_start = len(diag_sink)
    label = context or f"action {action_name!r}"
    known = known_connections if known_connections is not None else set()

    derived: set[str] = set()
    visited_actions: set[str] = set()

    def _visit_action(name: str) -> None:
        if name in visited_actions:
            return
        visited_actions.add(name)

        if conn_id := _connection_for_action_namespace(name, manifest):
            derived.add(conn_id)
            known.add(conn_id)

        if py_secrets := reg.action_secrets.get(name):
            derived.update(
                _resolve_secret_connections(
                    set(py_secrets),
                    owners,
                    context=f"{label} -> {name}",
                    diagnostics=diag_sink,
                    known_connections=known,
                    deferred_secret_refs=deferred_secret_refs,
                )
            )

        template = reg.templates.get(name)
        if template is None:
            is_known_python = name in reg.known_actions or name in reg.action_secrets
            if not is_known_python and name not in _PLATFORM_ACTION_NAMES:
                _record_error(
                    diag_sink,
                    WorkflowDependencyErrorCode.UNKNOWN_ACTION,
                    f"{label}: unknown action {name!r} "
                    "(not a registered registry action or template)",
                )
            return

        for step_action in template.step_actions:
            _visit_action(step_action)
        if template.secrets:
            derived.update(
                _resolve_secret_connections(
                    set(template.secrets),
                    owners,
                    context=f"{label} -> template {name}",
                    diagnostics=diag_sink,
                    known_connections=known,
                    deferred_secret_refs=deferred_secret_refs,
                )
            )

    _visit_action(action_name)
    if errors is not None:
        errors.extend(d.message for d in diag_sink[diag_start:])
    return derived


def _validate_workflow_action_upstream_refs(
    alias: str,
    defn: DSLInput,
    diagnostics: list[WorkflowDependencyDiagnostic],
) -> None:
    """Reject ``run_if``/``args`` expressions referencing non-upstream actions."""
    parents: dict[str, set[str]] = {}
    for action in defn.actions:
        direct_parents: set[str] = set()
        for dep in action.depends_on:
            try:
                src, _ = edge_components_from_dep(dep)
            except ValueError:
                _record_error(
                    diagnostics,
                    WorkflowDependencyErrorCode.INVALID_DEPENDS_ON,
                    f"workflow {alias!r} action {action.ref!r}: invalid depends_on ref {dep!r}",
                )
                continue
            direct_parents.add(src)
        parents[action.ref] = direct_parents

    # Compute transitive upstream ancestors for each action and catch cycles.
    ancestors: dict[str, set[str]] = {}
    reported_cycles: set[str] = set()

    def _compute_ancestors(ref: str, visiting: set[str]) -> set[str]:
        if ref in ancestors:
            return ancestors[ref]
        if ref in visiting:
            if ref not in reported_cycles:
                reported_cycles.add(ref)
                _record_error(
                    diagnostics,
                    WorkflowDependencyErrorCode.DEPENDS_ON_CYCLE,
                    f"workflow {alias!r}: depends_on cycle involving action {ref!r}",
                )
            return set()
        visiting.add(ref)
        found: set[str] = set()
        for parent in parents.get(ref, ()):
            if parent in parents:
                found.add(parent)
                found.update(_compute_ancestors(parent, visiting))
        visiting.remove(ref)
        ancestors[ref] = found
        return found

    for ref in parents:
        _compute_ancestors(ref, set())

    for action in defn.actions:
        upstream = ancestors.get(action.ref, set())
        fields_to_check = (
            ("run_if", action.run_if),
            ("args", action.args),
            ("for_each", action.for_each),
            ("wait_until", action.wait_until),
        )
        for field_name, field_value in fields_to_check:
            if field_value is None:
                continue
            try:
                referenced = extract_expressions({field_name: field_value}).get(
                    ExprContext.ACTIONS, set()
                )
            except (TracecatExpressionError, ValueError) as exc:
                _record_error(
                    diagnostics,
                    WorkflowDependencyErrorCode.INVALID_EXPRESSION,
                    f"workflow {alias!r} action {action.ref!r}: invalid expression in "
                    f"{field_name}: {exc}",
                )
                continue
            for dep_ref in sorted(referenced):
                if dep_ref not in upstream:
                    _record_error(
                        diagnostics,
                        WorkflowDependencyErrorCode.NON_UPSTREAM_REF,
                        f"workflow {alias!r} action {action.ref!r}: {field_name} "
                        f"references ACTIONS.{dep_ref} which is not an upstream "
                        "dependency in depends_on",
                    )


def analyze_content_pack_workflows(
    manifest: ContentPackManifest,
    *,
    workflow_specs: Mapping[str, WorkflowResourceSpec] | None = None,
    catalog: RegistryCatalog | None = None,
) -> dict[str, WorkflowDependencyReport]:
    """Derive and validate connection dependencies for every workflow in ``manifest``."""
    reg = catalog or load_registry_catalog()
    owners = _secret_owners(manifest)
    specs: dict[str, WorkflowResourceSpec] = (
        dict(workflow_specs)
        if workflow_specs is not None
        else {wf.alias: load_workflow_spec(wf) for wf in manifest.workflows}
    )
    wf_by_alias: dict[str, ContentPackWorkflow] = {
        wf.alias: wf for wf in manifest.workflows
    }

    def _derive_workflow(
        alias: str,
        *,
        stack: list[str],
        root_workflow: ContentPackWorkflow,
        diagnostics: list[WorkflowDependencyDiagnostic],
        known_connections: set[str],
        deferred_secret_refs: list[tuple[str, str]],
    ) -> tuple[set[str], set[str]]:
        """Return ``(unconditional_connections, conditional_connections)``."""
        spec = specs.get(alias)
        if spec is None:
            _record_error(
                diagnostics,
                WorkflowDependencyErrorCode.MISSING_WORKFLOW_SPEC,
                f"workflow {alias!r}: missing workflow spec",
            )
            return set(), set()

        defn = spec.definition
        if defn.config.environment != DEFAULT_SECRETS_ENVIRONMENT:
            _record_error(
                diagnostics,
                WorkflowDependencyErrorCode.FORBIDDEN_ENVIRONMENT,
                f"workflow {alias!r}: environment override "
                f"{defn.config.environment!r} is forbidden in builtin workflows",
            )
        owning_workflow = wf_by_alias.get(alias)
        _validate_workflow_action_upstream_refs(alias, defn, diagnostics)

        unconditional: set[str] = set()
        conditional: set[str] = set()

        # Check top-level return expressions for SECRETS.<name>.
        return_secrets = _extract_secret_refs(defn.returns)
        if return_secrets:
            unconditional.update(
                _resolve_secret_connections(
                    return_secrets,
                    owners,
                    context=f"workflow {alias!r} returns",
                    diagnostics=diagnostics,
                    known_connections=known_connections,
                    deferred_secret_refs=deferred_secret_refs,
                )
            )

        for action in defn.actions:
            is_conditional = action.run_if is not None
            target_set = conditional if is_conditional else unconditional
            action_ctx = f"workflow {alias!r} action {action.ref!r}"

            if action.environment not in (
                None,
                "",
                DEFAULT_SECRETS_ENVIRONMENT,
            ):
                _record_error(
                    diagnostics,
                    WorkflowDependencyErrorCode.FORBIDDEN_ENVIRONMENT,
                    f"{action_ctx}: environment override "
                    f"{action.environment!r} is forbidden in builtin workflows",
                )

            # Direct SECRETS.<name> references in action inputs and control flow.
            action_secret_refs = _extract_secret_refs(
                action.args
            ) | _extract_secret_refs(action.run_if)
            action_secret_refs.update(_extract_secret_refs(action.for_each))
            action_secret_refs.update(_extract_secret_refs(action.wait_until))
            if action_secret_refs:
                target_set.update(
                    _resolve_secret_connections(
                        action_secret_refs,
                        owners,
                        context=action_ctx,
                        diagnostics=diagnostics,
                        known_connections=known_connections,
                        deferred_secret_refs=deferred_secret_refs,
                    )
                )

            if action.action == PlatformAction.CHILD_WORKFLOW_EXECUTE:
                args = action.args if isinstance(action.args, Mapping) else {}
                env_override = args.get("environment")
                if env_override not in (None, ""):
                    _record_error(
                        diagnostics,
                        WorkflowDependencyErrorCode.FORBIDDEN_ENVIRONMENT,
                        f"{action_ctx}: environment override {env_override!r} "
                        "is forbidden in builtin workflows",
                    )
                child_alias = args.get("workflow_alias")
                child_id = args.get("workflow_id")
                is_dynamic = (
                    (isinstance(child_alias, str) and _EXPR_MARKER in child_alias)
                    or (isinstance(child_id, str) and _EXPR_MARKER in child_id)
                    or (child_alias is None and child_id is None)
                    or (child_alias is not None and not isinstance(child_alias, str))
                    or (child_id is not None and not isinstance(child_id, str))
                )
                if is_dynamic:
                    if (
                        owning_workflow is None
                        or action.ref not in owning_workflow.dynamic_child_overrides
                    ):
                        _record_error(
                            diagnostics,
                            WorkflowDependencyErrorCode.DYNAMIC_CHILD_OVERRIDE_REQUIRED,
                            f"{action_ctx}: dynamic core.workflow.execute target "
                            "requires an explicit entry in dynamic_child_overrides",
                        )
                    continue
                target_alias = child_alias or child_id
                assert isinstance(target_alias, str)
                if target_alias in stack:
                    cycle = " -> ".join([*stack, target_alias])
                    _record_error(
                        diagnostics,
                        WorkflowDependencyErrorCode.CHILD_WORKFLOW_CYCLE,
                        f"workflow {root_workflow.alias!r}: child workflow cycle detected ({cycle})",
                    )
                    continue
                if target_alias not in specs:
                    _record_error(
                        diagnostics,
                        WorkflowDependencyErrorCode.MISSING_CHILD_WORKFLOW,
                        f"{action_ctx}: child workflow {target_alias!r} not found in content pack",
                    )
                    continue
                child_uncond, child_cond = _derive_workflow(
                    target_alias,
                    stack=[*stack, target_alias],
                    root_workflow=root_workflow,
                    diagnostics=diagnostics,
                    known_connections=known_connections,
                    deferred_secret_refs=deferred_secret_refs,
                )
                if is_conditional:
                    conditional.update(child_uncond | child_cond)
                else:
                    unconditional.update(child_uncond)
                    conditional.update(child_cond)
                continue

            # Forbid environment overrides on any action args named `environment` if explicitly non-default
            # when targeting platform subflow/execution actions (already covered above).
            action_conns = derive_action_connections(
                action.action,
                manifest,
                catalog=reg,
                diagnostics=diagnostics,
                context=action_ctx,
                known_connections=known_connections,
                deferred_secret_refs=deferred_secret_refs,
            )
            target_set.update(action_conns)
            known_connections.update(action_conns)

        return unconditional, conditional

    reports: dict[str, WorkflowDependencyReport] = {}
    for workflow in manifest.workflows:
        report = WorkflowDependencyReport(alias=workflow.alias)
        known_connections: set[str] = set()
        deferred_secret_refs: list[tuple[str, str]] = []
        uncond, cond = _derive_workflow(
            workflow.alias,
            stack=[workflow.alias],
            root_workflow=workflow,
            diagnostics=report.diagnostics,
            known_connections=known_connections,
            deferred_secret_refs=deferred_secret_refs,
        )
        known_connections.update(uncond | cond)
        for secret_name, context in deferred_secret_refs:
            _resolve_secret_connections(
                {secret_name},
                owners,
                context=context,
                diagnostics=report.diagnostics,
                known_connections=known_connections,
            )
        report.derived_unconditional = uncond
        report.derived_conditional = cond

        derived_all = uncond | cond
        conditional_only = cond - uncond
        waived_map = {w.connection: w.reason for w in workflow.waived_requires}
        waived_set = set(waived_map)
        extra_set = set(workflow.extra_requires)
        optional_overrides = set(workflow.optional_branch_overrides)
        declared_set = set(workflow.requires)

        # Conditional-only branches require explicit override or waiver.
        for conn_id in sorted(conditional_only):
            if conn_id not in optional_overrides and conn_id not in waived_set:
                report.add_error(
                    WorkflowDependencyErrorCode.CONDITIONAL_ONLY_CONNECTION,
                    f"workflow {workflow.alias!r}: connection {conn_id!r} is only used in "
                    "conditional (run_if) actions; add it to optional_branch_overrides or waive it",
                )

        # Stale waivers / redundant extras.
        for conn_id in sorted(waived_set - derived_all):
            report.add_error(
                WorkflowDependencyErrorCode.STALE_WAIVER,
                f"workflow {workflow.alias!r}: waived connection {conn_id!r} was not derived",
            )
        for conn_id in sorted(extra_set & derived_all):
            report.add_error(
                WorkflowDependencyErrorCode.REDUNDANT_EXTRA,
                f"workflow {workflow.alias!r}: extra connection {conn_id!r} is already derived",
            )
        for conn_id in sorted(extra_set - declared_set):
            report.add_error(
                WorkflowDependencyErrorCode.UNDECLARED_EXTRA,
                f"workflow {workflow.alias!r}: extra connection {conn_id!r} must also appear in requires",
            )
        for conn_id in sorted(optional_overrides - conditional_only):
            report.add_error(
                WorkflowDependencyErrorCode.INVALID_OPTIONAL_OVERRIDE,
                f"workflow {workflow.alias!r}: optional_branch_overrides entry {conn_id!r} "
                "is not a conditional-only connection",
            )

        # Derived-but-undeclared (unless waived with a reason).
        for conn_id in sorted(derived_all - declared_set - waived_set):
            report.add_error(
                WorkflowDependencyErrorCode.UNDECLARED_CONNECTION,
                f"workflow {workflow.alias!r}: derived connection {conn_id!r} is undeclared "
                "in requires (add it or waive it with a reason)",
            )

        # Declared-but-not-derived (unless marked extra).
        for conn_id in sorted(declared_set - derived_all - extra_set):
            report.add_error(
                WorkflowDependencyErrorCode.NOT_DERIVED_CONNECTION,
                f"workflow {workflow.alias!r}: declared connection {conn_id!r} was not derived "
                "(remove it or mark it in extra_requires)",
            )

        expected = sorted((derived_all - waived_set) | extra_set)
        report.expected_requires = expected

        # Drift check (exact committed list vs expected canonical list).
        if list(workflow.requires) != expected and not any(
            d.code in _REQUIRES_MISMATCH_CODES for d in report.diagnostics
        ):
            report.add_error(
                WorkflowDependencyErrorCode.REQUIRES_DRIFT,
                f"workflow {workflow.alias!r}: requires drift — committed "
                f"{list(workflow.requires)!r} != expected {expected!r} "
                "(set requires to the expected list)",
            )

        reports[workflow.alias] = report

    return reports


def validate_content_pack_workflow_dependencies(
    manifest: ContentPackManifest,
    *,
    workflow_specs: Mapping[str, WorkflowResourceSpec] | None = None,
    catalog: RegistryCatalog | None = None,
) -> None:
    """Raise ``ValueError`` with every workflow dependency error if any check fails."""
    reports = analyze_content_pack_workflows(
        manifest, workflow_specs=workflow_specs, catalog=catalog
    )
    problems = [err for report in reports.values() for err in report.errors]
    if problems:
        raise ValueError("; ".join(problems))
