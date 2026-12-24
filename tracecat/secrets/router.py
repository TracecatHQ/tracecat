from typing import Any

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from tracecat.agent.channels.bots.udf_auth import (
    SlackChannelBotUdfAuthRead,
    get_slack_udf_bot_auth,
)
from tracecat.auth.dependencies import OrgActorRole, WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.errors import is_unique_violation
from tracecat.exceptions import (
    TracecatNotFoundError,
)
from tracecat.identifiers import SecretID
from tracecat.integrations.aws_assume_role import (
    build_workspace_external_id,
    get_tracecat_aws_account_id,
    get_tracecat_aws_principal_arn,
)
from tracecat.logger import logger
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.secrets.dependencies import AnySecretIDPath
from tracecat.secrets.enums import SecretSource, SecretType
from tracecat.secrets.schemas import (
    AwsAssumeRoleAccessRead,
    OrganizationSecretRead,
    SecretCreate,
    SecretDefinition,
    SecretRead,
    SecretReadMinimal,
    SecretSearch,
    SecretUpdate,
)
from tracecat.secrets.service import (
    SecretsService,
    is_external_reference,
    secret_key_names,
)

router = APIRouter(prefix="/secrets", tags=["secrets"])
org_router = APIRouter(prefix="/organization/secrets", tags=["organization-secrets"])


def _serialize_secret_read_minimal(
    *,
    service: SecretsService,
    secret: Any,
) -> SecretReadMinimal:
    source = SecretSource.LOCAL
    store_id = None
    store_name = None
    remote_reference = None
    if is_external_reference(secret):
        source = SecretSource(secret.source)
        store_id = secret.store_id
        store_name = secret.store.name if secret.store is not None else None
        remote_reference = secret.remote_reference
    try:
        keys = secret_key_names(service, secret)
        is_corrupted = False
    except (InvalidToken, ValidationError, ValueError) as e:
        keys = []
        is_corrupted = True
        logger.warning(
            "Failed to decrypt secret keys; returning secret without keys",
            secret_id=str(secret.id),
            secret_name=secret.name,
            secret_type=secret.type,
            error=str(e),
        )

    return SecretReadMinimal(
        id=secret.id,
        type=SecretType(secret.type),
        name=secret.name,
        description=secret.description,
        keys=keys,
        environment=secret.environment,
        is_corrupted=is_corrupted,
        source=source,
        store_id=store_id,
        store_name=store_name,
        remote_reference=remote_reference,
    )


@router.get("/search", response_model=list[SecretRead])
@require_scope("secret:read")
async def search_secrets(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    environment: str = Query(...),
    names: set[str] | None = Query(
        None, alias="name", description="Filter by secret name"
    ),
    ids: set[SecretID] | None = Query(
        None, alias="id", description="Filter by secret ID"
    ),
    types: set[SecretType] | None = Query(
        None, alias="type", description="Filter by secret type"
    ),
) -> list[SecretRead]:
    """Search secrets."""
    service = SecretsService(session, role=role)
    params: dict[str, Any] = {"environment": environment}
    if names:
        params["names"] = names
    if ids:
        params["ids"] = ids
    if types:
        params["types"] = types
    secrets = await service.search_secrets(SecretSearch(**params))
    return [SecretRead.from_database(secret) for secret in secrets]


@router.get("")
@require_scope("secret:read")
async def list_secrets(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    types: set[SecretType] | None = Query(
        None, alias="type", description="Filter by secret type"
    ),
) -> list[SecretReadMinimal]:
    """List user secrets."""
    service = SecretsService(session, role=role)
    secrets = await service.list_secrets(types=types)
    return [
        _serialize_secret_read_minimal(service=service, secret=secret)
        for secret in secrets
    ]


@router.get("/definitions", response_model=list[SecretDefinition])
@require_scope("secret:read")
async def list_secret_definitions(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> list[SecretDefinition]:
    """List aggregated secret definitions from the registry."""
    service = RegistryActionsService(session, role=role)
    definitions = await service.get_aggregated_secrets()
    return sorted(
        definitions,
        key=lambda definition: (-definition.action_count, definition.name),
    )


@router.get("/aws-assume-role", response_model=AwsAssumeRoleAccessRead)
@require_scope("secret:read")
async def get_aws_assume_role_access(
    *,
    role: WorkspaceActorRouteRole,
) -> AwsAssumeRoleAccessRead:
    """Get workspace-scoped AWS AssumeRole details for credential setup."""
    workspace_id = role.workspace_id
    if workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workspace context is required",
        )

    try:
        return AwsAssumeRoleAccessRead(
            tracecat_aws_account_id=get_tracecat_aws_account_id(),
            tracecat_aws_principal_arn=get_tracecat_aws_principal_arn(),
            external_id=build_workspace_external_id(workspace_id),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AWS AssumeRole access is not available right now.",
        ) from exc


@router.get("/slack-channel-bot-auth", response_model=SlackChannelBotUdfAuthRead)
@require_scope("secret:read")
async def get_slack_channel_bot_secret_auth(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> SlackChannelBotUdfAuthRead:
    """Get whether default-env Slack UDFs are backed by a workspace Slack channel bot."""
    return await get_slack_udf_bot_auth(session, role)


@router.get("/{secret_name}")
@require_scope("secret:read")
async def get_secret_by_name(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    secret_name: str,
) -> SecretRead:
    """Get a secret."""

    service = SecretsService(session, role=role)
    try:
        secret = await service.read_secret_by_name(secret_name)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret not found"
        ) from e
    return SecretRead.from_database(secret)


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("secret:create")
async def create_secret(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: SecretCreate,
) -> SecretReadMinimal:
    """Create a secret."""
    service = SecretsService(session, role=role)
    try:
        secret = await service.create_secret(params)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(e, "uq_secret_name_environment_workspace_id"):
            raise
        logger.error("Secret integrity error", e=str(e))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Secret already exists",
        ) from e
    return _serialize_secret_read_minimal(service=service, secret=secret)


@router.post("/{secret_id}", status_code=status.HTTP_200_OK)
@require_scope("secret:update")
async def update_secret_by_id(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    secret_id: AnySecretIDPath,
    params: SecretUpdate,
) -> SecretReadMinimal:
    """Update a secret by ID."""
    service = SecretsService(session, role)
    try:
        secret = await service.get_secret(secret_id)
        updated_secret = await service.update_secret(secret, params)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        ) from e
    except TracecatNotFoundError as e:
        logger.error("Secret not found", secret_id=secret_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret does not exist"
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(e, "uq_secret_name_environment_workspace_id"):
            raise
        logger.info("Secret already exists", secret_id=secret_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Secret already exists"
        ) from e
    return _serialize_secret_read_minimal(service=service, secret=updated_secret)


@router.delete("/{secret_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("secret:delete")
async def delete_secret_by_id(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    secret_id: AnySecretIDPath,
) -> None:
    """Delete a secret by ID."""
    service = SecretsService(session, role=role)
    try:
        secret = await service.get_secret(secret_id)
        await service.delete_secret(secret)
    except TracecatNotFoundError as e:
        logger.info(f"Secret {secret_id=} not found")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Secret does not exist"
        ) from e


@org_router.get("")
@require_scope("org:secret:read")
async def list_org_secrets(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    types: set[SecretType] | None = Query(
        None, alias="type", description="Filter by secret type"
    ),
) -> list[SecretReadMinimal]:
    """List organization secrets."""
    service = SecretsService(session, role=role)
    secrets = await service.list_org_secrets(types=types)
    return [
        _serialize_secret_read_minimal(service=service, secret=secret)
        for secret in secrets
    ]


@org_router.get("/{secret_name}")
@require_scope("org:secret:read")
async def get_org_secret_by_name(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    secret_name: str,
    environment: str | None = Query(None),
) -> OrganizationSecretRead:
    """Get an organization secret by name."""
    service = SecretsService(session, role=role)
    try:
        secret = await service.get_org_secret_by_name(secret_name, environment)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization secret not found",
        ) from e
    return OrganizationSecretRead.from_database(secret)


@org_router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("org:secret:create")
async def create_org_secret(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    params: SecretCreate,
) -> SecretReadMinimal:
    """Create an organization secret."""
    service = SecretsService(session, role=role)
    try:
        secret = await service.create_org_secret(params)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(
            e,
            "uq_organization_secret_organization_id_name_environment",
        ):
            raise
        logger.error("Organization secret integrity error", e=str(e))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Organization secret already exists",
        ) from e
    return _serialize_secret_read_minimal(service=service, secret=secret)


@org_router.post(
    "/{secret_id}",
    status_code=status.HTTP_200_OK,
)
@require_scope("org:secret:update")
async def update_org_secret_by_id(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    secret_id: AnySecretIDPath,
    params: SecretUpdate,
) -> SecretReadMinimal:
    """Update an organization secret by ID."""
    service = SecretsService(session, role)
    try:
        secret = await service.get_org_secret(secret_id)
        updated_secret = await service.update_org_secret(secret, params)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        ) from e
    except TracecatNotFoundError as e:
        logger.error("Organization secret not found", secret_id=secret_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization secret does not exist",
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(
            e,
            "uq_organization_secret_organization_id_name_environment",
        ):
            raise
        logger.info("Organization secret already exists", secret_id=secret_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Organization secret already exists",
        ) from e
    return _serialize_secret_read_minimal(service=service, secret=updated_secret)


@org_router.delete(
    "/{secret_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("org:secret:delete")
async def delete_org_secret_by_id(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    secret_id: AnySecretIDPath,
) -> None:
    """Delete an organization secret by ID."""
    service = SecretsService(session, role=role)
    try:
        secret = await service.get_org_secret(secret_id)
        await service.delete_org_secret(secret)
    except TracecatNotFoundError as e:
        logger.info(f"Organization secret {secret_id=} not found")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization secret does not exist",
        ) from e
