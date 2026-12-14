"""Lightweight dataclass declarations for registry secrets.

Sandboxed actions import ``RegistrySecret``, ``RegistryOAuthSecret``, and
``RegistrySecretType`` at module load time. Plain stdlib dataclasses avoid
importing Pydantic on action startup while sharing validation rules with
``tracecat_registry._internal.models``.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, field, fields
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

if TYPE_CHECKING:
    from pydantic import BaseModel
    from pydantic.fields import FieldInfo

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
_STRUCTURED_KEYS: dict[str, tuple[list[str], bool]] = {
    "ssh_key": (["PRIVATE_KEY"], False),
    "mtls": (["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"], True),
    "ca_cert": (["CA_CERTIFICATE"], False),
}


def validate_registry_secret_invariants(
    *,
    name: str,
    keys: list[str] | None,
    optional_keys: list[str] | None,
    secret_type: str,
) -> None:
    """Validate cross-field invariants shared by SDK dataclasses and Pydantic models."""
    if isinstance(name, str) and name.endswith("_oauth"):
        raise ValueError("OAuth secrets are not allowed to have keys or optional_keys")
    if keys is None and optional_keys is None:
        raise ValueError("At least one of 'keys' or 'optional_keys' must be specified")
    if expected := _STRUCTURED_KEYS.get(secret_type):
        expected_keys, any_order = expected
        actual = sorted(keys or []) if any_order else keys
        if actual != expected_keys:
            raise ValueError(
                f"{secret_type} secrets must declare keys={expected_keys!r}"
            )
        if optional_keys:
            raise ValueError(f"{secret_type} secrets cannot have optional_keys")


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


def _is_valid_key_list(value: object) -> bool:
    return value is None or (
        type(value) is list
        and all(
            type(item) is str and _SECRET_KEY_RE.search(item) is not None
            for item in value
        )
    )


class _LazyModelFields:
    """Lazy class attribute delegating ``model_fields`` to the Pydantic model."""

    __slots__ = ()

    def __get__(
        self, obj: _PydanticCompat | None, objtype: type[_PydanticCompat] | None = None
    ) -> dict[str, FieldInfo]:
        owner = objtype or type(obj)
        if not issubclass(owner, _PydanticCompat):
            raise AttributeError("model_fields")
        return owner._pydantic_model().model_fields


@dataclass(frozen=True, slots=True, kw_only=True)
class _PydanticCompat:
    """Shared lazy Pydantic fallback and compatibility shims for secret dataclasses."""

    _fields_set: frozenset[str] = field(
        default=frozenset(), repr=False, compare=False, init=False
    )

    if TYPE_CHECKING:
        model_fields: ClassVar[dict[str, FieldInfo]]
    else:
        model_fields = _LazyModelFields()

    @classmethod
    def _pydantic_model(cls) -> type[BaseModel]:
        raise NotImplementedError

    @classmethod
    def _extract_fields(
        cls, source: object, *, only: frozenset[str] | None = None
    ) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for f in fields(cls):
            if not f.init or (only is not None and f.name not in only):
                continue
            # getattr: read each public dataclass field generically across subclasses.
            val = getattr(source, f.name)
            values[f.name] = list(val) if type(val) is list else val
        return values

    def _infer_fields_set(self) -> frozenset[str]:
        present: set[str] = set()
        for f in fields(self):
            if not f.init:
                continue
            # getattr: inspect field values against defaults to track set fields.
            val = getattr(self, f.name)
            if (
                f.default is MISSING
                or type(val) is not type(f.default)
                or val != f.default
            ):
                present.add(f.name)
        return frozenset(present)

    def _to_pydantic(self) -> BaseModel:
        return self._pydantic_model()(
            **self._extract_fields(self, only=self._fields_set)
        )

    def _sync_from_pydantic(self) -> None:
        validated = self._to_pydantic()
        for name, val in self._extract_fields(validated).items():
            object.__setattr__(self, name, val)
        object.__setattr__(self, "_fields_set", frozenset(validated.model_fields_set))

    @classmethod
    def _from_pydantic(cls, model: BaseModel) -> Self:
        instance = cls(**cls._extract_fields(model))
        object.__setattr__(instance, "_fields_set", frozenset(model.model_fields_set))
        return instance

    @classmethod
    def model_validate(cls, obj: object, **kwargs: object) -> Self:
        """Validate input via the Pydantic model and return a dataclass instance."""
        payload = (
            cls._extract_fields(obj, only=obj._fields_set)
            if isinstance(obj, cls)
            else obj
        )
        validated = cls._pydantic_model().model_validate(
            payload,
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic
        )
        return cls._from_pydantic(validated)

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> Self:
        """Return a re-validated copy with optional field updates."""
        data = self._extract_fields(self, only=self._fields_set)
        if update:
            data.update(update)
        return type(self).model_validate(copy.deepcopy(data) if deep else data)

    def model_dump(self, **kwargs: object) -> dict[str, Any]:
        """Serialize to a dictionary; delegates to Pydantic when options are passed."""
        if not kwargs:
            return self._extract_fields(self)
        return self._to_pydantic().model_dump(
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic
        )

    def model_dump_json(self, **kwargs: object) -> str:
        """Serialize to a JSON string via the Pydantic model."""
        return self._to_pydantic().model_dump_json(
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic
        )

    @classmethod
    def model_json_schema(cls, *args: object, **kwargs: object) -> dict[str, Any]:
        """Generate JSON Schema via the Pydantic model."""
        return cls._pydantic_model().model_json_schema(
            *args,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic
            **kwargs,  # ty: ignore[invalid-argument-type] -- forwarded verbatim to Pydantic
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistrySecret(_PydanticCompat):
    """Custom secret declaration for a registry action."""

    type: Literal["custom"] = "custom"
    name: str
    keys: list[str] | None = None
    optional_keys: list[str] | None = None
    optional: bool = False
    secret_type: SecretKind = "custom"

    @classmethod
    def _pydantic_model(cls) -> type[BaseModel]:
        # Lazy import: sandboxed actions declare secrets without loading pydantic.
        from tracecat_registry._internal import models

        return models.RegistrySecret

    def __post_init__(self) -> None:
        object.__setattr__(self, "_fields_set", self._infer_fields_set())
        if not self._is_well_formed():
            self._sync_from_pydantic()
            return
        if self.keys is not None:
            object.__setattr__(self, "keys", list(self.keys))
        if self.optional_keys is not None:
            object.__setattr__(self, "optional_keys", list(self.optional_keys))

    def _is_well_formed(self) -> bool:
        if (
            type(self.type) is not str
            or self.type != "custom"
            or type(self.name) is not str
            or _SECRET_NAME_RE.search(self.name) is None
            or not _is_valid_key_list(self.keys)
            or not _is_valid_key_list(self.optional_keys)
            or type(self.optional) is not bool
            or type(self.secret_type) is not str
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


@dataclass(frozen=True, slots=True, kw_only=True, init=False)
class RegistryOAuthSecret(_PydanticCompat):
    """OAuth secret declaration for a provider."""

    type: Literal["oauth"] = "oauth"
    provider_id: str
    grant_type: OAuthGrantType
    optional: bool = False

    def __init__(
        self,
        *,
        type: Literal["oauth"] = "oauth",
        provider_id: str,
        grant_type: OAuthGrantType,
        optional: bool = False,
        name: str | None = None,
    ) -> None:
        object.__setattr__(self, "type", type)
        object.__setattr__(self, "provider_id", provider_id)
        object.__setattr__(self, "grant_type", grant_type)
        object.__setattr__(self, "optional", optional)
        object.__setattr__(self, "_fields_set", self._infer_fields_set())
        if not self._is_well_formed():
            self._sync_from_pydantic()
        if name is not None and name != self.name:
            raise ValueError(
                f"RegistryOAuthSecret name {name!r} does not match {self.name!r}"
            )

    @classmethod
    def _pydantic_model(cls) -> type[BaseModel]:
        # Lazy import: sandboxed actions declare secrets without loading pydantic.
        from tracecat_registry._internal import models

        return models.RegistryOAuthSecret

    def _is_well_formed(self) -> bool:
        return (
            type(self.type) is str
            and self.type == "oauth"
            and type(self.provider_id) is str
            and type(self.grant_type) is str
            and self.grant_type in VALID_OAUTH_GRANT_TYPES
            and type(self.optional) is bool
        )

    @property
    def name(self) -> str:
        return f"{self.provider_id}_oauth"

    @property
    def token_name(self) -> str:
        """Environment key name: ``<PROVIDER_ID>_[SERVICE|USER]_TOKEN``."""
        return oauth_token_name(self.provider_id, self.grant_type)

    def model_dump(self, **kwargs: object) -> dict[str, Any]:
        """Serialize to a dictionary including ``name``; delegates to Pydantic on options."""
        if not kwargs:
            return {**self._extract_fields(self), "name": self.name}
        return _PydanticCompat.model_dump(self, **kwargs)

    def __hash__(self) -> int:
        """Custom hash implementation based on relevant fields."""
        return hash((self.type, self.provider_id, self.grant_type, self.optional))


type RegistrySecretType = RegistrySecret | RegistryOAuthSecret
