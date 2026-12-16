"""Unit tests for skipping sandbox networking on offline built-in actions."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import ActionStatement, RunActionInput, RunContext
from tracecat.executor import action_runner
from tracecat.executor.action_runner import ActionRunner
from tracecat.executor.registry_resolver import _build_action_impl
from tracecat.executor.schemas import ActionImplementation, ResolvedContext
from tracecat.executor.secret_preprocessors import SecretEnvProjection
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.actions.schemas import (
    RegistryActionCreate,
    RegistryActionOptions,
    RegistryActionUpdate,
)
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.repository import RegisterKwargs, Repository
from tracecat.registry.versions.schemas import RegistryVersionManifestAction
from tracecat.sandbox.executor import ActionSandboxConfig, NsjailExecutor
from tracecat.sandbox.types import (
    SandboxNetworkPurpose,
    SandboxNetworkRequest,
    SandboxResult,
)


@pytest.fixture
def delegated_cgroup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide cgroup metadata for tests that mock nsjail execution."""
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.subtree_control").write_text("memory")
    (root / "cgroup.procs").touch()
    monkeypatch.setenv("TRACECAT__SANDBOX_CGROUP_PATH", str(root))
    return root


def _make_run_action_input(action_name: str) -> RunActionInput:
    wf_id = WorkflowUUID.new_uuid4()
    return RunActionInput(
        task=ActionStatement(
            action=action_name,
            args={},
            ref="step_1",
        ),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=f"{wf_id.short()}/exec_test",
            wf_run_id=uuid.uuid4(),
            environment="test",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(origins={}, actions={}),
    )


def _make_role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-executor"],
    )


def _empty_secret_projection() -> SecretEnvProjection:
    return SecretEnvProjection(env={}, mask_values=set())


@pytest.mark.anyio
async def test_offline_builtin_skips_sandbox_network_and_keeps_clone_newnet(
    tmp_path: Path,
    delegated_cgroup: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del delegated_cgroup
    runner = ActionRunner(cache_dir=tmp_path / "cache")
    captured: list[ActionSandboxConfig] = []

    async def fake_execute_action(
        _self: NsjailExecutor,
        _job_dir: Path,
        config: ActionSandboxConfig,
    ) -> SandboxResult:
        captured.append(config)
        return SandboxResult(success=True, output={"reshaped": True})

    monkeypatch.setattr(NsjailExecutor, "execute_action", fake_execute_action)

    run_input = _make_run_action_input("core.transform.reshape")
    role = _make_role()
    resolved_context = ResolvedContext(
        action_impl=ActionImplementation(
            type="udf",
            action_name="core.transform.reshape",
            module="tracecat_registry.core.transform",
            name="reshape",
            origin=DEFAULT_REGISTRY_ORIGIN,
            requires_network=False,
        ),
        evaluated_args={"value": {"a": 1}},
        workspace_id=str(role.workspace_id),
        workflow_id=str(run_input.run_context.wf_id),
        run_id=str(run_input.run_context.wf_run_id),
        executor_token="token",
    )

    result = await runner._execute_sandboxed(
        input=run_input,
        role=role,
        registry_paths=[],
        secret_projection=_empty_secret_projection(),
        resolved_context=resolved_context,
    )

    assert result == {"reshaped": True}
    assert len(captured) == 1
    assert captured[0].network is None

    # Verify the generated nsjail config keeps network namespace isolation
    # while skipping NSTUN and resolver mounts.
    rootfs = tmp_path / "rootfs"
    for sub in ("usr", "lib", "bin", "etc"):
        (rootfs / sub).mkdir(parents=True)
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    executor = NsjailExecutor(
        rootfs_path=str(rootfs),
        cache_dir=str(tmp_path / "pkg_cache"),
        cgroup_mount=None,
    )
    cfg = executor._build_action_config(job_dir, captured[0])
    assert "clone_newnet: true" in cfg
    assert "user_net {" not in cfg
    assert "/etc/resolv.conf" not in cfg
    assert not (job_dir / "resolv.conf").exists()


@pytest.mark.anyio
async def test_builtin_requiring_network_keeps_sandbox_network(
    tmp_path: Path,
    delegated_cgroup: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del delegated_cgroup
    runner = ActionRunner(cache_dir=tmp_path / "cache")
    captured: list[ActionSandboxConfig] = []

    async def fake_execute_action(
        _self: NsjailExecutor,
        _job_dir: Path,
        config: ActionSandboxConfig,
    ) -> SandboxResult:
        captured.append(config)
        return SandboxResult(success=True, output={"ok": True})

    monkeypatch.setattr(NsjailExecutor, "execute_action", fake_execute_action)

    run_input = _make_run_action_input("core.http_request")
    role = _make_role()
    resolved_context = ResolvedContext(
        action_impl=ActionImplementation(
            type="udf",
            action_name="core.http_request",
            module="tracecat_registry.core.http",
            name="http_request",
            origin=DEFAULT_REGISTRY_ORIGIN,
        ),
        evaluated_args={"url": "https://example.com"},
        workspace_id=str(role.workspace_id),
        workflow_id=str(run_input.run_context.wf_id),
        run_id=str(run_input.run_context.wf_run_id),
        executor_token="token",
    )

    await runner._execute_sandboxed(
        input=run_input,
        role=role,
        registry_paths=[],
        secret_projection=_empty_secret_projection(),
        resolved_context=resolved_context,
    )

    assert len(captured) == 1
    assert captured[0].network == SandboxNetworkRequest(SandboxNetworkPurpose.ACTION)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "origin",
    ["git+https://example.com/custom-registry.git", "local", None],
)
async def test_custom_origin_with_requires_network_false_still_gets_network(
    tmp_path: Path,
    delegated_cgroup: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str | None,
) -> None:
    del delegated_cgroup
    runner = ActionRunner(cache_dir=tmp_path / "cache")
    captured: list[ActionSandboxConfig] = []

    async def fake_execute_action(
        _self: NsjailExecutor,
        _job_dir: Path,
        config: ActionSandboxConfig,
    ) -> SandboxResult:
        captured.append(config)
        return SandboxResult(success=True, output={"ok": True})

    monkeypatch.setattr(NsjailExecutor, "execute_action", fake_execute_action)

    run_input = _make_run_action_input("custom.offline_claim")
    role = _make_role()
    resolved_context = ResolvedContext(
        action_impl=ActionImplementation(
            type="udf",
            action_name="custom.offline_claim",
            module="custom_registry.actions",
            name="offline_claim",
            origin=origin,
            requires_network=False,
        ),
        evaluated_args={},
        workspace_id=str(role.workspace_id),
        workflow_id=str(run_input.run_context.wf_id),
        run_id=str(run_input.run_context.wf_run_id),
        executor_token="token",
    )

    await runner._execute_sandboxed(
        input=run_input,
        role=role,
        registry_paths=[],
        secret_projection=_empty_secret_projection(),
        resolved_context=resolved_context,
    )

    assert len(captured) == 1
    assert captured[0].network == SandboxNetworkRequest(SandboxNetworkPurpose.ACTION)


@pytest.mark.anyio
async def test_offline_builtin_with_active_tunnel_route_keeps_gateway_network(
    tmp_path: Path,
    delegated_cgroup: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del delegated_cgroup
    runner = ActionRunner(cache_dir=tmp_path / "cache")
    captured: list[ActionSandboxConfig] = []

    async def fake_execute_action(
        _self: NsjailExecutor,
        _job_dir: Path,
        config: ActionSandboxConfig,
    ) -> SandboxResult:
        captured.append(config)
        return SandboxResult(success=True, output={"ok": True})

    monkeypatch.setattr(NsjailExecutor, "execute_action", fake_execute_action)
    monkeypatch.setattr(
        action_runner,
        "_tunnel_route",
        lambda _input, _ctx: ("http://10.0.0.2:8080", "10.0.0.2", 8080),
    )

    run_input = _make_run_action_input("core.transform.reshape")
    role = _make_role()
    resolved_context = ResolvedContext(
        action_impl=ActionImplementation(
            type="udf",
            action_name="core.transform.reshape",
            module="tracecat_registry.core.transform",
            name="reshape",
            origin=DEFAULT_REGISTRY_ORIGIN,
            requires_network=False,
        ),
        evaluated_args={"value": 1},
        workspace_id=str(role.workspace_id),
        workflow_id=str(run_input.run_context.wf_id),
        run_id=str(run_input.run_context.wf_run_id),
        executor_token="token",
    )

    await runner._execute_sandboxed(
        input=run_input,
        role=role,
        registry_paths=[],
        secret_projection=_empty_secret_projection(),
        resolved_context=resolved_context,
    )

    assert len(captured) == 1
    assert captured[0].network is not None
    assert captured[0].network.purpose == SandboxNetworkPurpose.ACTION
    assert captured[0].network.policy is not None


def test_old_manifests_and_schemas_without_requires_network_default_to_true() -> None:
    legacy_options = RegistryActionOptions.model_validate(
        {"include_in_schema": True, "requires_approval": False}
    )
    assert legacy_options.requires_network is True

    legacy_impl = ActionImplementation.model_validate(
        {
            "type": "udf",
            "action_name": "core.transform.reshape",
            "module": "tracecat_registry.core.transform",
            "name": "reshape",
            "origin": DEFAULT_REGISTRY_ORIGIN,
        }
    )
    assert legacy_impl.requires_network is True

    legacy_manifest_action = RegistryVersionManifestAction.model_validate(
        {
            "namespace": "core.transform",
            "name": "reshape",
            "action_type": "udf",
            "description": "Reshape",
            "interface": {"expects": {}, "returns": {}},
            "implementation": {
                "type": "udf",
                "url": DEFAULT_REGISTRY_ORIGIN,
                "module": "tracecat_registry.core.transform",
                "name": "reshape",
            },
            "options": {"include_in_schema": True, "requires_approval": False},
        }
    )
    resolved_legacy = _build_action_impl(
        "core.transform.reshape",
        legacy_manifest_action,
        origin=DEFAULT_REGISTRY_ORIGIN,
    )
    assert resolved_legacy.requires_network is True

    offline_manifest_action = RegistryVersionManifestAction(
        namespace="core.transform",
        name="reshape",
        action_type="udf",
        description="Reshape",
        interface={"expects": {}, "returns": {}},
        implementation={
            "type": "udf",
            "url": DEFAULT_REGISTRY_ORIGIN,
            "module": "tracecat_registry.core.transform",
            "name": "reshape",
        },
        options=RegistryActionOptions(requires_network=False),
    )
    resolved_offline = _build_action_impl(
        "core.transform.reshape",
        offline_manifest_action,
        origin=DEFAULT_REGISTRY_ORIGIN,
    )
    assert resolved_offline.requires_network is False


def test_builtin_offline_opt_out_registration_metadata() -> None:
    from tracecat_registry.core import http, require, transform

    offline_fns = [
        transform.reshape,
        transform.filter,
        transform.is_in,
        transform.not_in,
        transform.apply,
        transform.map,
        transform.drop_nulls,
        transform.flatten_json,
        transform.eval_jsonpaths,
        require.require,
    ]
    networked_fns = [
        http.http_request,
        transform.deduplicate,
        transform.is_duplicate,
    ]

    for fn in offline_fns:
        udf_kwargs = getattr(fn, "__tracecat_udf_kwargs")
        assert udf_kwargs["requires_network"] is False
        kwargs = RegisterKwargs.model_validate(udf_kwargs)
        assert kwargs.requires_network is False

    for fn in networked_fns:
        udf_kwargs = getattr(fn, "__tracecat_udf_kwargs")
        assert udf_kwargs["requires_network"] is True

    repo = Repository(origin=DEFAULT_REGISTRY_ORIGIN)
    repo._register_udf_from_function(transform.reshape, name="reshape")
    repo._register_udf_from_function(http.http_request, name="http_request")

    reshape_bound = repo.get("core.transform.reshape")
    http_bound = repo.get("core.http_request")
    assert reshape_bound.requires_network is False
    assert http_bound.requires_network is True

    repo_id = uuid.uuid4()
    reshape_create = RegistryActionCreate.from_bound(reshape_bound, repo_id)
    http_create = RegistryActionCreate.from_bound(http_bound, repo_id)
    assert reshape_create.options.requires_network is False
    assert http_create.options.requires_network is True

    reshape_update = RegistryActionUpdate.from_bound(reshape_bound)
    http_update = RegistryActionUpdate.from_bound(http_bound)
    assert reshape_update.options is not None
    assert reshape_update.options.requires_network is False
    assert http_update.options is not None
    assert http_update.options.requires_network is True
