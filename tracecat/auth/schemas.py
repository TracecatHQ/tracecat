import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Self

from fastapi_users import schemas
from pydantic import (
    UUID4,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    field_validator,
)


# === Users ===
class UserRole(StrEnum):
    BASIC = "basic"
    ADMIN = "admin"


class UserStatus(StrEnum):
    LIVE = "live"
    INVITED = "invited"
    DEACTIVATED = "deactivated"


class UserRead(schemas.BaseUser[uuid.UUID]):
    role: UserRole
    first_name: str | None = None
    last_name: str | None = None
    settings: dict[str, Any]

    @classmethod
    def system(cls) -> Self:
        return cls(
            id=uuid.uuid4(),
            email="system@tracecat.com",
            role=UserRole.ADMIN,
            first_name="System",
            last_name="",
            settings={},
        )


class UserReadMinimal(BaseModel):
    id: uuid.UUID
    email: EmailStr
    role: UserRole
    first_name: str | None = None
    last_name: str | None = None


class UserSearchRead(BaseModel):
    """Identity fields returned by the org-scoped user email search."""

    id: uuid.UUID
    email: EmailStr
    first_name: str | None = None
    last_name: str | None = None


class UserCreate(schemas.BaseUserCreate):
    first_name: str | None = None
    last_name: str | None = None
    invitation_token: str | None = None

    def create_update_dict(self) -> dict[str, Any]:
        # Exclude invitation_token from the dict passed to the database
        # since it's not a column on the User model
        d = super().create_update_dict()
        d.pop("invitation_token", None)
        return d


class UserUpdate(schemas.BaseUserUpdate):
    role: UserRole | None = None
    first_name: str | None = None
    last_name: str | None = None
    settings: dict[str, Any] | None = None


class UserSelfUpdate(BaseModel):
    """Profile fields a user may change on their own account.

    Password changes go through the dedicated endpoint, which requires the
    current password. Email changes are admin-only because the new address
    isn't verified.
    """

    model_config = ConfigDict(extra="forbid")

    first_name: str | None = None
    last_name: str | None = None
    settings: dict[str, Any] | None = None

    @field_validator("settings")
    @classmethod
    def _validate_settings(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        normalized = dict(value)
        if "default_organization_id" in normalized:
            raw_org = normalized["default_organization_id"]
            if raw_org is not None:
                if not isinstance(raw_org, str):
                    raise ValueError(
                        "default_organization_id must be a UUID string or null"
                    )
                try:
                    normalized["default_organization_id"] = str(uuid.UUID(raw_org))
                except ValueError as exc:
                    raise ValueError(
                        "default_organization_id must be a valid UUID"
                    ) from exc

        if "default_workspaces" in normalized:
            raw_workspaces = normalized["default_workspaces"]
            if raw_workspaces is not None:
                if not isinstance(raw_workspaces, dict):
                    raise ValueError(
                        "default_workspaces must be an object mapping org UUIDs to workspace UUIDs"
                    )
                normalized_map: dict[str, str | None] = {}
                for raw_org_id, raw_ws_id in raw_workspaces.items():
                    if not isinstance(raw_org_id, str):
                        raise ValueError("default_workspaces keys must be UUID strings")
                    try:
                        org_key = str(uuid.UUID(raw_org_id))
                    except ValueError as exc:
                        raise ValueError(
                            "default_workspaces keys must be valid UUIDs"
                        ) from exc
                    if raw_ws_id is None:
                        normalized_map[org_key] = None
                    elif isinstance(raw_ws_id, str):
                        try:
                            normalized_map[org_key] = str(uuid.UUID(raw_ws_id))
                        except ValueError as exc:
                            raise ValueError(
                                "default_workspaces values must be valid UUIDs or null"
                            ) from exc
                    else:
                        raise ValueError(
                            "default_workspaces values must be UUID strings or null"
                        )
                normalized["default_workspaces"] = normalized_map
        return normalized


class LoginMethodsRead(BaseModel):
    """Sign-in methods the current user can manage from their account settings."""

    password: bool = Field(
        description="Whether the user can sign in with, and change, a local password"
    )


class PasswordChange(BaseModel):
    current_password: SecretStr = Field(min_length=1)
    new_password: SecretStr = Field(min_length=1)


# === Sessions ===
class SessionRead(BaseModel):
    id: UUID4
    created_at: datetime
    user_id: UUID4
    user_email: EmailStr
    ip_address: str | None = None
    user_agent: str | None = None
    last_seen_at: datetime | None = None


class ScopeDeniedErrorDetail(BaseModel):
    """Structured explanation of an authorization scope denial."""

    code: Literal["insufficient_scope"]
    message: str
    required_scopes: list[str]
    missing_scopes: list[str]


class ScopeDeniedResponse(BaseModel):
    """HTTP 403 response emitted by the scope-denial exception handler."""

    error: ScopeDeniedErrorDetail
