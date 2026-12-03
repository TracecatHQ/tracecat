import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import jwt
import pytest
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry import RegistryOAuthSecret, SecretNotFoundError

from tests.support.executor_backend import TestBackend
from tracecat import config
from tracecat.auth.executor_tokens import verify_executor_token
from tracecat.auth.types import Role
from tracecat.db.models import RegistryVersion
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import (
    ActionRetryPolicy,
    ActionStatement,
    RunActionInput,
    RunContext,
)
from tracecat.exceptions import ExecutionError, LoopExecutionError
from tracecat.executor import secret_preprocessors
from tracecat.executor import service as executor_service
from tracecat.executor.schemas import ActionImplementation, ExecutorActionErrorInfo
from tracecat.executor.service import (
    dispatch_action,
    flatten_wrapped_exc_error_group,
)
from tracecat.expressions.expectations import ExpectedField
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.integrations.enums import OAuthGrantType
from tracecat.integrations.schemas import ProviderKey
from tracecat.integrations.service import IntegrationService
from tracecat.logger import logger
from tracecat.registry.actions.bound import BoundRegistryAction
from tracecat.registry.actions.schemas import (
    ActionStep,
    RegistryActionCreate,
    TemplateAction,
    TemplateActionDefinition,
)
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.repository import Repository
from tracecat.registry.versions.schemas import RegistryVersionManifestAction
from tracecat.registry.versions.service import RegistryVersionsService
from tracecat.secrets.constants import MASK_VALUE
from tracecat.secrets.schemas import SecretCreate, SecretKeyValue
from tracecat.secrets.service import SecretsService
from tracecat.variables.schemas import VariableCreate
from tracecat.variables.service import VariablesService

TEST_VERSION = "test-version"


async def create_manifest_for_actions(
    session: AsyncSession,
    repo_id: UUID,
    actions: list[BoundRegistryAction],
    organization_id: UUID | None,
) -> RegistryLock:
    """Create a RegistryVersion with manifest for the given actions.

    Returns a RegistryLock that can be used in RunActionInput.
    """
    assert organization_id is not None, "organization_id must be provided"

    from sqlalchemy import select

    from tracecat.db.models import RegistryRepository

    # Query the repository to get the origin
    result = await session.execute(
        select(RegistryRepository).where(RegistryRepository.id == repo_id)
    )
    repo = result.scalar_one()
    origin = repo.origin

    # Build manifest actions dict
    manifest_actions = {}
    action_bindings = {}

    for bound_action in actions:
        action_create = RegistryActionCreate.from_bound(bound_action, repo_id)
        action_name = f"{action_create.namespace}.{action_create.name}"
        manifest_action = RegistryVersionManifestAction.from_action_create(
            action_create
        )
        manifest_actions[action_name] = manifest_action.model_dump(mode="json")
        action_bindings[action_name] = origin

    # Add core.transform.reshape which is often used in tests
    core_reshape_impl = {
        "type": "udf",
        "url": origin,  # Required field
        "module": "tracecat_registry.core.transform",
        "name": "reshape",
    }
    manifest_actions["core.transform.reshape"] = {
        "namespace": "core.transform",
        "name": "reshape",
        "action_type": "udf",
        "description": "Transform data",
        "interface": {"expects": {}, "returns": None},
        "implementation": core_reshape_impl,
    }
    action_bindings["core.transform.reshape"] = origin

    manifest = {
        "schema_version": "1.0",
        "actions": manifest_actions,
    }

    # Create RegistryVersion
    rv = RegistryVersion(
        organization_id=organization_id,
        repository_id=repo_id,
        version=TEST_VERSION,
        manifest=manifest,
        tarball_uri="s3://test/test.tar.gz",
    )
    session.add(rv)
    await session.commit()

    # Populate index from manifest
    versions_svc = RegistryVersionsService(session)
    await versions_svc.populate_index_from_manifest(rv, commit=True)

    return RegistryLock(
        origins={origin: TEST_VERSION},
        actions=action_bindings,
    )


def make_registry_lock(action: str, origin: str = "tracecat_registry") -> RegistryLock:
    """Helper to create a RegistryLock for a single action.

    Note: This is for unit tests with mocked resolution. For integration tests,
    use create_manifest_for_actions() to create proper database entries.
    """
    return RegistryLock(
        origins={origin: TEST_VERSION},
        actions={action: origin},
    )


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        pytest.param(
            Role(type="service", service_id="tracecat-mcp"),
            "agent",
            id="agent-service",
        ),
        pytest.param(
            Role(type="service", service_id="tracecat-executor"),
            "workflow",
            id="workflow",
        ),
    ],
)
def test_execution_origin_for_role(
    role: Role,
    expected: str,
) -> None:
    assert executor_service._execution_origin_for_role(role) == expected


async def run_action_test(input: RunActionInput, role: Role) -> Any:
    """Test helper: execute action using production code path.

    Uses dispatch_action to ensure proper service-layer orchestration
    for both UDF and template actions.
    """
    from tracecat.contexts import ctx_role

    token = ctx_role.set(role)
    try:
        backend = TestBackend()
        return await dispatch_action(backend, input)
    finally:
        ctx_role.reset(token)


@pytest.fixture
def mock_run_context():
    wf_id = "wf-" + "0" * 32
    exec_id = "exec-" + "0" * 32
    wf_exec_id = f"{wf_id}:{exec_id}"
    run_id = uuid.uuid4()
    return RunContext(
        wf_id=WorkflowUUID.from_legacy(wf_id),
        wf_exec_id=wf_exec_id,
        wf_run_id=run_id,
        environment="default",
        logical_time=datetime.now(UTC),
    )


@pytest.mark.anyio
async def test_template_step_token_preserves_root_execution_claims(
    mock_run_context: RunContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    root_action = "testing.template"
    step_action = "core.script.run_python"
    agent_session_id = uuid.uuid4()
    action_impl = ActionImplementation(
        type="udf",
        action_name=step_action,
        module="tracecat_registry.core.python",
        name="run_python",
    )

    async def resolve_action(*_args: Any, **_kwargs: Any) -> ActionImplementation:
        return action_impl

    monkeypatch.setattr(
        executor_service.registry_resolver,
        "resolve_action",
        resolve_action,
    )
    input = RunActionInput(
        task=ActionStatement(ref="template", action=root_action, args={}),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        agent_session_id=agent_session_id,
        tool_call_id="toolu_1",
        registry_lock=make_registry_lock(step_action),
    )
    parent_resolved = executor_service.ResolvedContext(
        action_impl=ActionImplementation(
            type="template",
            action_name=root_action,
            template_definition={},
        ),
        evaluated_args={},
        workspace_id=str(role.workspace_id),
        workflow_id=str(mock_run_context.wf_id),
        run_id=str(mock_run_context.wf_run_id),
        executor_token="parent-token",
    )

    step_resolved = await executor_service._prepare_step_context(
        step_action=step_action,
        evaluated_args={},
        parent_resolved=parent_resolved,
        input=input,
        role=role,
    )

    claims = verify_executor_token(step_resolved.executor_token)
    assert claims.execution_origin == "agent"
    assert claims.root_action == root_action
    assert claims.agent_session_id == agent_session_id
    assert claims.tool_call_id == "toolu_1"
    assert claims.wf_exec_id == str(mock_run_context.wf_exec_id)


def test_workflow_token_omits_untrusted_agent_session_id(
    mock_run_context: RunContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    input = RunActionInput(
        task=ActionStatement(
            ref="action",
            action="core.http_request",
            args={"agent_session_id": str(uuid.uuid4())},
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        agent_session_id=uuid.uuid4(),
        tool_call_id="toolu_1",
        registry_lock=make_registry_lock("core.http_request"),
    )

    token = executor_service._mint_action_executor_token(input, role)

    claims = verify_executor_token(token)
    assert claims.execution_origin == "workflow"
    assert claims.agent_session_id is None
    assert claims.tool_call_id is None


def _token_lifetime_seconds(token: str) -> int:
    claims = jwt.decode(token, options={"verify_signature": False})
    return claims["exp"] - claims["iat"]


@pytest.mark.parametrize(
    ("action_timeout", "expected_lifetime"),
    [
        # A long action: its token outlives the whole executor activity (action
        # timeout + 600 s platform allowance for sandbox preparation), so a
        # capacity wait retried until the action ends never meets an expired
        # token.
        pytest.param(1800, 1800 + 600, id="long"),
        # A short action keeps the deployment TTL as the floor.
        pytest.param(60, 900, id="short"),
        # An unbounded timeout can't mint a token valid for years.
        pytest.param(10**9, executor_service.ACTION_TOKEN_MAX_TTL_SECONDS, id="capped"),
    ],
)
def test_action_token_outlives_the_action_timeout(
    mock_run_context: RunContext,
    monkeypatch: pytest.MonkeyPatch,
    action_timeout: int,
    expected_lifetime: int,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", "test-service-key")
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_TOKEN_TTL_SECONDS", 900)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_ACTIVITY_PLATFORM_TIMEOUT", 600.0)
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
    )
    input = RunActionInput(
        task=ActionStatement(
            ref="action",
            action="core.script.run_python",
            args={},
            retry_policy=ActionRetryPolicy(timeout=action_timeout),
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=make_registry_lock("core.script.run_python"),
    )

    token = executor_service._mint_action_executor_token(input, role)

    assert _token_lifetime_seconds(token) == expected_lifetime
    # Only the lifetime changes; the token's scope is the same.
    claims = verify_executor_token(token)
    assert claims.workspace_id == workspace_id
    assert claims.wf_id == str(mock_run_context.wf_id)
    assert claims.wf_exec_id == str(mock_run_context.wf_exec_id)
    assert claims.execution_origin == "workflow"
    assert claims.root_action == "core.script.run_python"


@pytest.fixture(scope="function")
def mock_package(tmp_path):
    """Pytest fixture that creates a mock package with files and cleans up after the test."""
    import sys
    from importlib.machinery import ModuleSpec
    from types import ModuleType

    # Create a new module
    test_module = ModuleType("test_module")

    # Create a module spec for the test module
    module_spec = ModuleSpec("test_module", None)
    test_module.__spec__ = module_spec
    # Set __path__ to the temporary directory
    test_module.__path__ = [str(tmp_path)]

    try:
        # Add the module to sys.modules
        sys.modules["test_module"] = test_module
        # Create a file for the sync function
        base_path = Path(__file__)
        path = base_path.joinpath("../../data/actions/udfs.py").resolve()
        logger.info("PATH", path=path)
        tmp_path.joinpath("udfs.py").symlink_to(path)
        yield test_module
    finally:
        # Clean up
        del sys.modules["test_module"]


@pytest.mark.integration
@pytest.mark.anyio
async def test_executor_can_run_udf_with_secrets(
    mock_package, test_role, db_session_with_repo, mock_run_context, monkeysession
):
    """Test that the executor can run a UDF with secrets through Ray."""
    session, db_repo_id = db_session_with_repo

    from tracecat import config

    monkeysession.setattr(config, "TRACECAT__UNSAFE_DISABLE_SM_MASKING", True)

    # Arrange
    repo = Repository()
    repo._register_udfs_from_package(mock_package)

    # Sanity check: Returns None because we haven't set secrets
    with pytest.raises(SecretNotFoundError):
        repo.get("testing.fetch_secret").fn("TEST_UDF_SECRET_KEY")

    sec_service = SecretsService(session, role=test_role)
    try:
        await sec_service.create_secret(
            SecretCreate(
                name="test",
                environment="default",
                keys=[
                    SecretKeyValue(
                        key="TEST_UDF_SECRET_KEY",
                        value=SecretStr("__SECRET_VALUE_UDF__"),
                    )
                ],
            )
        )

        ra_service = RegistryActionsService(session, role=test_role)
        await ra_service.create_action(
            RegistryActionCreate.from_bound(
                repo.get("testing.fetch_secret"), db_repo_id
            )
        )

        # Create manifest for the test actions
        registry_lock = await create_manifest_for_actions(
            session,
            db_repo_id,
            [repo.get("testing.fetch_secret")],
            test_role.organization_id,
        )

        input = RunActionInput(
            task=ActionStatement(
                ref="test",
                action="testing.fetch_secret",
                run_if=None,
                for_each=None,
                args={"secret_key_name": "TEST_UDF_SECRET_KEY"},
            ),
            exec_context=create_default_execution_context(),
            run_context=mock_run_context,
            registry_lock=registry_lock,
        )

        # Act
        result = await run_action_test(input, test_role)

        # Assert
        assert result == "__SECRET_VALUE_UDF__"
    finally:
        secret = await sec_service.get_secret_by_name("test")
        await sec_service.delete_secret(secret)


@pytest.mark.integration
@pytest.mark.anyio
async def test_executor_can_run_template_action_with_oauth(
    test_role, db_session_with_repo, mock_run_context
):
    """Test that Template Action steps correctly pull in OAuth secrets.

    This test validates that:
    1. OAuth integrations are properly loaded
    2. OAUTH.* expressions resolve correctly
    3. OAuth tokens are mirrored to SECRETS.* for backward compatibility
    4. Template actions can access both namespaces
    """

    session, db_repo_id = db_session_with_repo
    # Test OAuth token value
    oauth_token_value = "__TEST_OAUTH_TOKEN_VALUE__"

    # 1. Create OAuth integration
    svc = IntegrationService(session, role=test_role)
    await svc.store_integration(
        provider_key=ProviderKey(
            id="microsoft_teams",
            grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        ),
        access_token=SecretStr(oauth_token_value),
        refresh_token=None,
        expires_in=3600,
    )

    # 3. Create a test template action that uses both OAuth and legacy secrets
    # This tests that OAuth tokens are properly resolved and available
    test_action = TemplateAction(
        type="action",
        definition=TemplateActionDefinition(
            title="Test OAuth Action",
            description="Test that OAuth tokens are resolved correctly",
            name="oauth_test",
            namespace="testing.oauth",
            display_group="Testing",
            expects={
                "message": ExpectedField(
                    type="str",
                    description="A test message",
                )
            },
            secrets=[
                RegistryOAuthSecret(
                    provider_id="microsoft_teams",
                    grant_type="authorization_code",
                )
            ],
            steps=[
                ActionStep(
                    ref="verify_tokens",
                    action="core.transform.reshape",
                    args={
                        "value": {
                            "oauth_token": "${{ SECRETS.microsoft_teams_oauth.MICROSOFT_TEAMS_USER_TOKEN }}",
                        }
                    },
                )
            ],
            returns="${{ steps.verify_tokens.result }}",
        ),
    )

    # 4. Register the test template action in the repository
    # NOTE: We use the Repository class to register template actions in memory
    # This allows us to test template execution without database registration
    repo = Repository()
    repo.register_template_action(test_action)

    ra_service = RegistryActionsService(session, role=test_role)
    await ra_service.create_action(
        RegistryActionCreate.from_bound(
            repo.get("testing.oauth.oauth_test"), db_repo_id
        )
    )

    # Create manifest for the test actions
    registry_lock = await create_manifest_for_actions(
        session,
        db_repo_id,
        [repo.get("testing.oauth.oauth_test")],
        test_role.organization_id,
    )

    # 5. Create and run the action
    input = RunActionInput(
        task=ActionStatement(
            ref="test",
            action="testing.oauth.oauth_test",
            run_if=None,
            for_each=None,
            args={"message": "test message"},
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=registry_lock,
    )

    # Act
    result = await run_action_test(input, test_role)

    # Assert - the template returns the result from the reshape step
    # which contains oauth_token
    assert isinstance(result, dict), f"Expected dict result, got {type(result)}"
    assert "oauth_token" in result, (
        f"Expected 'oauth_token' in result, got {result.keys()}"
    )

    # Verify the values
    assert result["oauth_token"] == oauth_token_value, (
        f"OAuth token from SECRETS namespace mismatch. "
        f"Expected {oauth_token_value}, got {result['oauth_token']}"
    )


@pytest.mark.integration
@pytest.mark.anyio
async def test_executor_can_run_udf_with_oauth(
    mock_package, test_role, db_session_with_repo, mock_run_context, monkeysession
):
    """Test that the executor can run a UDF with OAuth secrets through Ray.

    This test validates that:
    1. OAuth integrations are properly loaded for UDFs
    2. OAuth tokens are accessible via the SECRETS namespace in UDFs
    3. UDFs can directly access OAuth tokens through the secrets manager
    """

    session, db_repo_id = db_session_with_repo

    from tracecat import config

    monkeysession.setattr(config, "TRACECAT__UNSAFE_DISABLE_SM_MASKING", True)

    # Test OAuth token value
    oauth_token_value = "__TEST_UDF_OAUTH_TOKEN_VALUE__"

    # 1. Create OAuth integration
    svc = IntegrationService(session, role=test_role)
    await svc.store_integration(
        provider_key=ProviderKey(
            id="microsoft_teams",
            grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        ),
        access_token=SecretStr(oauth_token_value),
        refresh_token=None,
        expires_in=3600,
    )

    # 2. Register UDFs including the OAuth one
    repo = Repository()
    repo._register_udfs_from_package(mock_package)

    # Sanity check: Verify the OAuth UDF is registered
    assert "testing.fetch_oauth_token" in repo

    # 3. Create registry action for the OAuth UDF
    ra_service = RegistryActionsService(session, role=test_role)
    await ra_service.create_action(
        RegistryActionCreate.from_bound(
            repo.get("testing.fetch_oauth_token"), db_repo_id
        )
    )

    # Create manifest for the test actions
    registry_lock = await create_manifest_for_actions(
        session,
        db_repo_id,
        [repo.get("testing.fetch_oauth_token")],
        test_role.organization_id,
    )

    # 4. Create and run the action
    input = RunActionInput(
        task=ActionStatement(
            ref="test",
            action="testing.fetch_oauth_token",
            run_if=None,
            for_each=None,
            args={},
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=registry_lock,
    )

    # Act
    result = await run_action_test(input, test_role)

    # Assert - the UDF returns the OAuth token value
    assert result == oauth_token_value, (
        f"OAuth token from UDF mismatch. Expected {oauth_token_value}, got {result}"
    )

    expression_input = RunActionInput(
        task=ActionStatement(
            ref="test",
            action="core.transform.reshape",
            args={
                "value": "${{ SECRETS.microsoft_teams_oauth.MICROSOFT_TEAMS_USER_TOKEN }}",
            },
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=registry_lock,
    )
    result = await run_action_test(expression_input, test_role)
    assert result == oauth_token_value, (
        f"OAuth token from secret expression mismatch. Expected {oauth_token_value}, got {result}"
    )


@pytest.mark.anyio
async def test_dispatcher(
    mock_package,
    test_role,
    mock_run_context,
    db_session_with_repo,
):
    """Try to replicate `Error in loop` error, where usually we fail validation inside the executor loop.

    We will execute everything in the current thread.
    1. Add mock package with a function that will raise an error
    """
    from tests.support.executor_backend import TestBackend
    from tracecat.contexts import ctx_role

    # Set up the role context for dispatch_action
    token = ctx_role.set(test_role)

    session, db_repo_id = db_session_with_repo
    repo = Repository()
    repo._register_udfs_from_package(mock_package)

    # Sanity check: We've registered the UDFs correctly
    assert repo.get("testing.add_100").fn(1) == 101  # type: ignore
    assert repo.get("testing.add_nums").fn([1, 2, 3, 4, 5]) == 15  # type: ignore

    ra_service = RegistryActionsService(session, role=test_role)
    await ra_service.create_action(
        RegistryActionCreate.from_bound(repo.get("testing.add_100"), db_repo_id)
    )
    await ra_service.create_action(
        RegistryActionCreate.from_bound(repo.get("testing.add_nums"), db_repo_id)
    )

    # Create manifest for the test actions
    registry_lock = await create_manifest_for_actions(
        session,
        db_repo_id,
        [repo.get("testing.add_100"), repo.get("testing.add_nums")],
        test_role.organization_id,
    )

    input = RunActionInput(
        task=ActionStatement(
            ref="test",
            action="testing.add_100",
            run_if=None,
            args={"num": "${{ var.x }}"},
            for_each="${{ for var.x in [1,2,3,4,5] }}",
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=registry_lock,
    )

    # Act
    backend = TestBackend()
    try:
        result = await dispatch_action(backend, input)

        # This should run correctly
        assert result == [101, 102, 103, 104, 105]

        # Now, force a validation error
        # This fails because the loop variable is None, but it expects an int

        input = RunActionInput(
            task=ActionStatement(
                ref="test",
                action="testing.add_100",
                run_if=None,
                args={"num": "${{ var.x }}"},
                for_each="${{ for var.x in [1,2,None,4,5] }}",
            ),
            exec_context=create_default_execution_context(),
            run_context=mock_run_context,
            registry_lock=registry_lock,
        )

        # Act
        with pytest.raises(LoopExecutionError) as e:
            await dispatch_action(backend, input)
        assert len(e.value.loop_errors) == 1
        assert e.value.loop_errors[0].info.loop_iteration == 2
        assert e.value.loop_errors[0].info.loop_vars is None

        # Try another dispatch with a different error

        input = RunActionInput(
            task=ActionStatement(
                ref="test",
                action="testing.add_nums",
                run_if=None,
                args={"nums": "${{ FN.flatten(var.x) }}"},
                for_each="${{ for var.x in [[1], None, [3], [4], [5]] }}",
            ),
            exec_context=create_default_execution_context(),
            run_context=mock_run_context,
            registry_lock=registry_lock,
        )
        # Act
        with pytest.raises(LoopExecutionError) as e:
            await dispatch_action(backend, input)
        assert len(e.value.loop_errors) == 1
        assert e.value.loop_errors[0].info.loop_iteration == 1
        assert e.value.loop_errors[0].info.loop_vars is None
    finally:
        ctx_role.reset(token)


@pytest.mark.anyio
async def test_dispatch_action_for_each_uses_configured_worker_limit(
    monkeypatch,
    test_role,
    mock_run_context,
):
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY", 2)

    active_iterations = 0
    max_active_iterations = 0

    async def fake_invoke_once(
        backend: TestBackend,
        input: RunActionInput,
        ctx: Any,
        iteration: int | None = None,
        loop_context: Any = None,
    ) -> int:
        nonlocal active_iterations, max_active_iterations

        assert iteration is not None
        active_iterations += 1
        max_active_iterations = max(max_active_iterations, active_iterations)
        try:
            await asyncio.sleep(0.01)
            local_vars = input.exec_context.get("var")
            assert local_vars is not None
            return local_vars["x"]
        finally:
            active_iterations -= 1

    monkeypatch.setattr(executor_service, "invoke_once", fake_invoke_once)

    input = RunActionInput(
        task=ActionStatement(
            ref="test",
            action="testing.add_100",
            run_if=None,
            args={"num": "${{ var.x }}"},
            for_each="${{ for var.x in [1,2,3,4,5,6] }}",
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=make_registry_lock("testing.add_100"),
    )

    result = await dispatch_action(TestBackend(), input)

    assert result == [1, 2, 3, 4, 5, 6]
    assert max_active_iterations == 2


@pytest.mark.anyio
async def test_dispatch_action_for_each_finishes_after_iteration_error(
    monkeypatch,
    test_role,
    mock_run_context,
):
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY", 1)

    seen: list[int] = []

    async def fake_invoke_once(
        backend: TestBackend,
        input: RunActionInput,
        ctx: Any,
        iteration: int | None = None,
        loop_context: Any = None,
    ) -> int:
        assert iteration is not None
        local_vars = input.exec_context.get("var")
        assert local_vars is not None
        value = local_vars["x"]
        seen.append(value)
        if value == 2:
            raise ExecutionError(
                info=ExecutorActionErrorInfo(
                    action_name=input.task.action,
                    type="ValueError",
                    message="bad loop item",
                    filename=__file__,
                    function="fake_invoke_once",
                    loop_iteration=iteration,
                )
            )
        return value

    monkeypatch.setattr(executor_service, "invoke_once", fake_invoke_once)

    input = RunActionInput(
        task=ActionStatement(
            ref="test",
            action="testing.add_100",
            run_if=None,
            args={"num": "${{ var.x }}"},
            for_each="${{ for var.x in [1,2,3] }}",
        ),
        exec_context=create_default_execution_context(),
        run_context=mock_run_context,
        registry_lock=make_registry_lock("testing.add_100"),
    )

    with pytest.raises(LoopExecutionError) as e:
        await dispatch_action(TestBackend(), input)

    assert seen == [1, 2, 3]
    assert len(e.value.loop_errors) == 1
    assert e.value.loop_errors[0].info.loop_iteration == 1
    assert e.value.loop_errors[0].info.loop_vars is None


@pytest.mark.anyio
async def test_for_each_resolves_credentials_once_per_loop(
    monkeypatch,
    test_role,
    mock_run_context,
    db_session_with_repo,
):
    """A loop's database reads and STS calls do not grow with its item count.

    Secrets, OAuth tokens, workspace variables and the STS session are resolved
    once for the loop, and every item's result is still masked.
    """
    monkeypatch.setattr(config, "TRACECAT__UNSAFE_DISABLE_SM_MASKING", False)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_FOR_EACH_MAX_CONCURRENCY", 4)
    session, db_repo_id = db_session_with_repo

    await SecretsService(session, role=test_role).create_secret(
        SecretCreate(
            name="test",
            environment="default",
            keys=[SecretKeyValue(key="KEY", value=SecretStr("__LOOP_SECRET__"))],
        )
    )
    await SecretsService(session, role=test_role).create_secret(
        SecretCreate(
            name="amazon_s3",
            environment="default",
            keys=[
                SecretKeyValue(
                    key="AWS_ROLE_ARN",
                    value=SecretStr("arn:aws:iam::123456789012:role/loop-role"),
                ),
                SecretKeyValue(key="AWS_REGION", value=SecretStr("__LOOP_REGION__")),
            ],
        )
    )
    await IntegrationService(session, role=test_role).store_integration(
        provider_key=ProviderKey(
            id="microsoft_teams", grant_type=OAuthGrantType.AUTHORIZATION_CODE
        ),
        access_token=SecretStr("__LOOP_OAUTH_TOKEN__"),
        refresh_token=None,
        expires_in=3600,
    )
    await VariablesService(session, role=test_role).create_variable(
        VariableCreate(name="cfg", values={"label": "loop-label"})
    )
    registry_lock = await create_manifest_for_actions(
        session, db_repo_id, [], test_role.organization_id
    )

    assume_role = AsyncMock(
        return_value={
            "AccessKeyId": "ASIA_LOOP_KEY",
            "SecretAccessKey": "loop-secret-access-key",
            "SessionToken": "loop-session-token",
            "Expiration": datetime.now(UTC) + timedelta(hours=1),
        }
    )
    monkeypatch.setattr(secret_preprocessors, "_assume_role_via_irsa", assume_role)

    statements = 0

    def count_statement(*_: Any) -> None:
        nonlocal statements
        statements += 1

    async def run_loop(n: int) -> tuple[list[Any], int, int]:
        nonlocal statements
        statements = 0
        assume_role.reset_mock()
        input = RunActionInput(
            task=ActionStatement(
                ref="loop",
                action="core.transform.reshape",
                args={
                    "value": {
                        "item": "${{ var.x }}",
                        "label": "${{ VARS.cfg.label }}",
                        "secret": "${{ SECRETS.test.KEY }}",
                        "region": "${{ SECRETS.amazon_s3.AWS_REGION }}",
                        "oauth": (
                            "${{ SECRETS.microsoft_teams_oauth"
                            ".MICROSOFT_TEAMS_USER_TOKEN }}"
                        ),
                    }
                },
                for_each=f"${{{{ for var.x in FN.range(0, {n}) }}}}",
            ),
            exec_context=create_default_execution_context(),
            run_context=mock_run_context,
            registry_lock=registry_lock,
        )
        event.listen(Engine, "before_cursor_execute", count_statement)
        try:
            result = await run_action_test(input, test_role)
        finally:
            event.remove(Engine, "before_cursor_execute", count_statement)
        return result, statements, assume_role.await_count

    # Warm the registry caches so both measured loops start from the same state.
    await run_loop(1)
    _, single_statements, single_sts_calls = await run_loop(1)
    results, loop_statements, loop_sts_calls = await run_loop(100)

    assert single_statements > 0
    assert loop_statements == single_statements
    assert single_sts_calls == loop_sts_calls == 1
    assert results == [
        {
            "item": i,
            "label": "loop-label",
            "secret": MASK_VALUE,
            "region": MASK_VALUE,
            "oauth": MASK_VALUE,
        }
        for i in range(100)
    ]


@pytest.fixture
def sample_execution_error() -> ExecutionError:
    """Create a sample ExecutionError for testing."""
    return ExecutionError(
        info=ExecutorActionErrorInfo(
            action_name="test_action",
            type="ValueError",
            message="Test error",
            filename=__file__,
            function="sample_execution_error",
        )
    )


def test_flatten_single_error(sample_execution_error: ExecutionError) -> None:
    """Test flattening a single ExecutionError."""
    result = flatten_wrapped_exc_error_group(sample_execution_error)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0] == sample_execution_error


def test_flatten_exception_group(sample_execution_error: ExecutionError) -> None:
    """Test flattening an ExceptionGroup containing ExecutionErrors."""
    # Create an ExceptionGroup with multiple ExecutionErrors
    eg = ExceptionGroup(
        "test_group",
        [sample_execution_error, sample_execution_error, sample_execution_error],
    )

    result = flatten_wrapped_exc_error_group(eg)
    assert isinstance(result, list)
    assert len(result) == 3
    assert all(isinstance(err, ExecutionError) for err in result)


def test_flatten_nested_exception_groups(
    sample_execution_error: ExecutionError,
) -> None:
    """Test flattening nested ExceptionGroups containing ExecutionErrors."""
    # Create nested ExceptionGroups
    inner_group = ExceptionGroup(
        "inner_group", [sample_execution_error, sample_execution_error]
    )
    outer_group = ExceptionGroup("outer_group", [sample_execution_error, inner_group])

    result = flatten_wrapped_exc_error_group(outer_group)  # type: ignore
    assert isinstance(result, list)
    assert len(result) == 3  # 1 from outer + 2 from inner
    assert all(isinstance(err, ExecutionError) for err in result)
