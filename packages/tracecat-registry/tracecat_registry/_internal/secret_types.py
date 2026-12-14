"""Lightweight dataclass declarations for registry secrets.

Sandboxed actions import ``RegistrySecret``, ``RegistryOAuthSecret``, and
``RegistrySecretType`` at module load time. Keeping these declarations as plain
stdlib dataclasses avoids importing Pydantic during action cold start while
sharing validation rules with the server-side Pydantic models in
``tracecat_registry._internal.models``.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

if TYPE_CHECKING:
    from pydantic.fields import FieldInfo

    from tracecat_registry._internal.models import (
        RegistryOAuthSecret as PydanticRegistryOAuthSecret,
    )
    from tracecat_registry._internal.models import (
        RegistrySecret as PydanticRegistrySecret,
    )

type SecretKind = Literal["custom", "ssh_key", "mtls", "ca_cert"]
type OAuthGrantType = Literal["authorization_code", "client_credentials"]

SECRET_NAME_PATTERN = r"[a-z0-9_]+"
SECRET_KEY_PATTERN = r"[a-zA-Z0-9_]+"

_SECRET_NAME_RE = re.compile(SECRET_NAME_PATTERN)
_SECRET_KEY_RE = re.compile(SECRET_KEY_PATTERN)

VALID_SECRET_TYPES: frozenset[str] = frozenset({"custom", "ssh_key", "mtls", "ca_cert"})
VALID_OAUTH_GRANT_TYPES: frozenset[str] = frozenset(
    {"authorization_code", "client_credentials"}
)


def validate_registry_secret_invariants(
    *,
    name: str,
    keys: list[str] | None,
    optional_keys: list[str] | None,
    secret_type: str,
) -> None:
    """Validate cross-field invariants shared by SDK dataclasses and Pydantic models."""
    if isinstance(name, str) and name.endswith("_oauth"):
        # Cannot have a RegistrySecret with _oauth suffix
        raise ValueError("OAuth secrets are not allowed to have keys or optional_keys")

    if keys is None and optional_keys is None:
        raise ValueError("At least one of 'keys' or 'optional_keys' must be specified")

    # Validate structured secret types have exact key shapes
    match secret_type:
        case "ssh_key":
            if keys != ["PRIVATE_KEY"]:
                raise ValueError("ssh_key secrets must declare keys=['PRIVATE_KEY']")
            if optional_keys:
                raise ValueError("ssh_key secrets cannot have optional_keys")
        case "mtls":
            if sorted(keys or []) != ["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"]:
                raise ValueError(
                    "mtls secrets must declare "
                    "keys=['TLS_CERTIFICATE', 'TLS_PRIVATE_KEY']"
                )
            if optional_keys:
                raise ValueError("mtls secrets cannot have optional_keys")
        case "ca_cert":
            if keys != ["CA_CERTIFICATE"]:
                raise ValueError("ca_cert secrets must declare keys=['CA_CERTIFICATE']")
            if optional_keys:
                raise ValueError("ca_cert secrets cannot have optional_keys")


def oauth_token_name(provider_id: str, grant_type: str) -> str:
    """Derive the environment secret key name for an OAuth secret."""
    prefix = provider_id.upper()
    match grant_type:
        case "client_credentials":
            return f"{prefix}_SERVICE_TOKEN"
        case "authorization_code":
            return f"{prefix}_USER_TOKEN"
        case _:
            raise ValueError(f"Invalid grant type: {grant_type}")


def _is_valid_secret_key_list(value: object) -> bool:
    return type(value) is list and all(
        type(item) is str and _SECRET_KEY_RE.search(item) is not None for item in value
    )


def _pydantic_secret_model() -> type[PydanticRegistrySecret]:
    # Lazy import: sandboxed actions declare secrets without loading pydantic.
    from tracecat_registry._internal.models import RegistrySecret as PydanticModel

    return PydanticModel


def _pydantic_oauth_model() -> type[PydanticRegistryOAuthSecret]:
    # Lazy import: sandboxed actions declare secrets without loading pydantic.
    from tracecat_registry._internal.models import (
        RegistryOAuthSecret as PydanticModel,
    )

    return PydanticModel


class _LazyModelFields:
    """Lazy class attribute delegating ``model_fields`` to the Pydantic model."""

    __slots__ = ("_is_oauth",)

    def __init__(self, *, is_oauth: bool) -> None:
        self._is_oauth = is_oauth

    def __get__(
        self,
        obj: object,
        objtype: type | None = None,
    ) -> dict[str, FieldInfo]:
        model = _pydantic_oauth_model() if self._is_oauth else _pydantic_secret_model()
        return model.model_fields


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistrySecret:
    """Custom secret declaration for a registry action."""

    type: Literal["custom"] = "custom"
    name: str
    """The name of the secret."""
    keys: list[str] | None = None
    """Keys that are required to be set in the environment."""
    optional_keys: list[str] | None = None
    """Keys that are optional to be set in the environment."""
    optional: bool = False
    """Indicates if the secret is optional."""
    secret_type: SecretKind = "custom"
    """Declared secret type. Structured types enforce fixed key shapes."""

    if TYPE_CHECKING:
        model_fields: ClassVar[dict[str, FieldInfo]]
    else:
        model_fields = _LazyModelFields(is_oauth=False)

    def __post_init__(self) -> None:
        if self._is_well_formed():
            if self.keys is not None:
                object.__setattr__(self, "keys", list(self.keys))
            if self.optional_keys is not None:
                object.__setattr__(self, "optional_keys", list(self.optional_keys))
            return

        validated = _pydantic_secret_model()(
            type=self.type,
            name=self.name,
            keys=self.keys,
            optional_keys=self.optional_keys,
            optional=self.optional,
            secret_type=self.secret_type,
        )
        object.__setattr__(self, "type", validated.type)
        object.__setattr__(self, "name", validated.name)
        object.__setattr__(
            self,
            "keys",
            list(validated.keys) if validated.keys is not None else None,
        )
        object.__setattr__(
            self,
            "optional_keys",
            (
                list(validated.optional_keys)
                if validated.optional_keys is not None
                else None
            ),
        )
        object.__setattr__(self, "optional", validated.optional)
        object.__setattr__(self, "secret_type", validated.secret_type)

    def _is_well_formed(self) -> bool:
        if type(self.type) is not str or self.type != "custom":
            return False
        if type(self.name) is not str or _SECRET_NAME_RE.search(self.name) is None:
            return False
        if self.keys is not None and not _is_valid_secret_key_list(self.keys):
            return False
        if self.optional_keys is not None and not _is_valid_secret_key_list(
            self.optional_keys
        ):
            return False
        if type(self.optional) is not bool:
            return False
        if (
            type(self.secret_type) is not str
            or self.secret_type not in VALID_SECRET_TYPES
        ):
            return False
        try:
            validate_registry_secret_invariants(
                name=self.name,
                keys=self.keys,
                optional_keys=self.optional_keys,
                secret_type=self.secret_type,
            )
        except ValueError:
            return False
        return True

    def _field_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "name": self.name,
            "keys": list(self.keys) if self.keys is not None else None,
            "optional_keys": (
                list(self.optional_keys) if self.optional_keys is not None else None
            ),
            "optional": self.optional,
            "secret_type": self.secret_type,
        }

    def _to_pydantic(self) -> PydanticRegistrySecret:
        return _pydantic_secret_model()(**self._field_dict())

    @classmethod
    def _from_pydantic(cls, model: PydanticRegistrySecret) -> Self:
        return cls(
            type=model.type,
            name=model.name,
            keys=list(model.keys) if model.keys is not None else None,
            optional_keys=(
                list(model.optional_keys) if model.optional_keys is not None else None
            ),
            optional=model.optional,
            secret_type=model.secret_type,
        )

    @classmethod
    def model_validate(cls, obj: object, **kwargs: object) -> Self:
        """Validate input via the Pydantic model and return a dataclass instance."""
        payload = obj._field_dict() if isinstance(obj, cls) else obj
        validated = _pydantic_secret_model().model_validate(
            payload,
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_validate
        )
        return cls._from_pydantic(validated)

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Return a re-validated copy with optional field updates."""
        data = self._field_dict()
        if update:
            data.update(update)
        if deep:
            data = copy.deepcopy(data)
        return type(self).model_validate(data)

    def model_dump(self, **kwargs: object) -> dict[str, Any]:
        """Serialize to a dictionary; delegates to Pydantic when options are passed."""
        if not kwargs:
            return self._field_dict()
        return self._to_pydantic().model_dump(
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_dump
        )

    def model_dump_json(self, **kwargs: object) -> str:
        """Serialize to a JSON string via the Pydantic model."""
        return self._to_pydantic().model_dump_json(
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_dump_json
        )

    @classmethod
    def model_json_schema(cls, *args: object, **kwargs: object) -> dict[str, Any]:
        """Generate JSON Schema via the Pydantic model."""
        return _pydantic_secret_model().model_json_schema(
            *args,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_json_schema
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_json_schema
        )

    def __hash__(self) -> int:
        """Custom hash implementation based on relevant fields."""
        return hash(
            (
                self.type,
                self.name,
                tuple(self.keys) if self.keys else None,
                tuple(self.optional_keys) if self.optional_keys else None,
                self.optional,
                self.secret_type,
            )
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistryOAuthSecret:
    """OAuth secret declaration for a provider."""

    type: Literal["oauth"] = "oauth"
    provider_id: str
    """The provider id of the secret."""
    grant_type: OAuthGrantType
    """The grant type for the OAuth secret."""
    optional: bool = False
    """Indicates if the OAuth secret is optional."""

    if TYPE_CHECKING:
        model_fields: ClassVar[dict[str, FieldInfo]]
    else:
        model_fields = _LazyModelFields(is_oauth=True)

    def __post_init__(self) -> None:
        if (
            type(self.type) is str
            and self.type == "oauth"
            and type(self.provider_id) is str
            and type(self.grant_type) is str
            and self.grant_type in VALID_OAUTH_GRANT_TYPES
            and type(self.optional) is bool
        ):
            return

        validated = _pydantic_oauth_model()(
            type=self.type,
            provider_id=self.provider_id,
            grant_type=self.grant_type,
            optional=self.optional,
        )
        object.__setattr__(self, "type", validated.type)
        object.__setattr__(self, "provider_id", validated.provider_id)
        object.__setattr__(self, "grant_type", validated.grant_type)
        object.__setattr__(self, "optional", validated.optional)

    @property
    def name(self) -> str:
        return f"{self.provider_id}_oauth"

    @property
    def token_name(self) -> str:
        """The keyname for the OAuth secret.

        `SECRETS.<provider_id>.<prefix>_[SERVICE|USER]_TOKEN`

        <prefix> is the provider_id in uppercase.
        """
        return oauth_token_name(self.provider_id, self.grant_type)

    def _field_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "provider_id": self.provider_id,
            "grant_type": self.grant_type,
            "optional": self.optional,
        }

    def _to_pydantic(self) -> PydanticRegistryOAuthSecret:
        return _pydantic_oauth_model()(**self._field_dict())

    @classmethod
    def _from_pydantic(cls, model: PydanticRegistryOAuthSecret) -> Self:
        return cls(
            type=model.type,
            provider_id=model.provider_id,
            grant_type=model.grant_type,
            optional=model.optional,
        )

    @classmethod
    def model_validate(cls, obj: object, **kwargs: object) -> Self:
        """Validate input via the Pydantic model and return a dataclass instance."""
        payload = obj._field_dict() if isinstance(obj, cls) else obj
        validated = _pydantic_oauth_model().model_validate(
            payload,
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_validate
        )
        return cls._from_pydantic(validated)

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Return a re-validated copy with optional field updates."""
        data = self._field_dict()
        if update:
            data.update(update)
        if deep:
            data = copy.deepcopy(data)
        return type(self).model_validate(data)

    def model_dump(self, **kwargs: object) -> dict[str, Any]:
        """Serialize to a dictionary including ``name``; delegates to Pydantic on options."""
        if not kwargs:
            return {
                "type": self.type,
                "provider_id": self.provider_id,
                "grant_type": self.grant_type,
                "optional": self.optional,
                "name": self.name,
            }
        return self._to_pydantic().model_dump(
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_dump
        )

    def model_dump_json(self, **kwargs: object) -> str:
        """Serialize to a JSON string via the Pydantic model."""
        return self._to_pydantic().model_dump_json(
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_dump_json
        )

    @classmethod
    def model_json_schema(cls, *args: object, **kwargs: object) -> dict[str, Any]:
        """Generate JSON Schema via the Pydantic model."""
        return _pydantic_oauth_model().model_json_schema(
            *args,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_json_schema
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic model_json_schema
        )

    def __hash__(self) -> int:
        """Custom hash implementation based on relevant fields."""
        return hash((self.type, self.provider_id, self.grant_type, self.optional))


type RegistrySecretType = RegistrySecret | RegistryOAuthSecret
