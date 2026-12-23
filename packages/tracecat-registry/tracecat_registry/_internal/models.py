from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    TypeAdapter,
    computed_field,
    model_validator,
)

from tracecat_registry._internal.secret_types import (
    SECRET_KEY_PATTERN,
    SECRET_NAME_PATTERN,
    oauth_token_name,
    validate_registry_secret_invariants,
)
from tracecat_registry._internal.secret_types import (
    RegistryOAuthSecret as SDKRegistryOAuthSecret,
)
from tracecat_registry._internal.secret_types import (
    RegistrySecret as SDKRegistrySecret,
)

"""
IMPORTANT: Pydantic Annotated Metadata Ordering

Pydantic v2 processes Annotated metadata in a specific order that is CRITICAL to understand:

1. RIGHT-TO-LEFT pass: Pydantic walks metadata from right to left, executing BeforeValidators
   immediately as it encounters them.

2. LEFT-TO-RIGHT pass: After reaching the leftmost item, Pydantic walks back left to right,
   executing AfterValidators, applying Field constraints, etc.

This means:
- BeforeValidators on the RIGHT execute BEFORE those on the LEFT
- Field(discriminator="type") must see the final, transformed data
- If your BeforeValidator adds/modifies fields that discriminator needs,
  the BeforeValidator MUST be to the RIGHT of Field()

Example of CORRECT ordering:
```python
type T = Annotated[
    Union[A, B],
    Field(discriminator="type"),                    # ← Needs "type" field to exist
    BeforeValidator(add_type_field_if_missing),     # ← Adds "type" field (runs first)
]
```

Example of INCORRECT ordering:
```python
type T = Annotated[
    Union[A, B],
    BeforeValidator(add_type_field_if_missing),     # ← Runs second (too late!)
    Field(discriminator="type"),                    # ← Runs first, "type" doesn't exist yet
]
```

This is why our RegistrySecretType uses Field() first, then BeforeValidator() - the validator
adds the "type" field that the discriminator requires.

See: https://docs.pydantic.dev/latest/concepts/validators/#ordering-of-validators-within-annotated
"""

SecretName = Annotated[str, StringConstraints(pattern=SECRET_NAME_PATTERN)]
"""Validator for a secret name. e.g. 'aws_access_key_id'"""

SecretKey = Annotated[str, StringConstraints(pattern=SECRET_KEY_PATTERN)]
"""Validator for a secret key. e.g. 'access_key_id'"""

# Keep in sync with tracecat.identifiers.workflow.WF_EXEC_ID_SCHEMA_PATTERN
# (parity pinned by tests/registry/test_workflow_sdk.py).
WF_EXEC_ID_PATTERN = r"(wf-[0-9a-f]{32}|wf_[0-9a-zA-Z]+)[:/]((exec_[0-9a-zA-Z]+|exec-[\w-]+|(?:sch-[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-.*))"

WorkflowExecutionID = Annotated[str, StringConstraints(pattern=WF_EXEC_ID_PATTERN)]
"""Validator for a workflow execution ID. e.g. 'wf_.../exec_...'"""


class RegistrySecret(BaseModel):
    type: Literal["custom"] = Field(default="custom", frozen=True)

    name: SecretName
    """The name of the secret."""

    keys: list[SecretKey] | None = None
    """Keys that are required to be set in the environment."""

    optional_keys: list[SecretKey] | None = None
    """Keys that are optional to be set in the environment."""

    optional: bool = False
    """Indicates if the secret is optional."""

    secret_type: Literal["custom", "ssh_key", "mtls", "ca_cert"] = "custom"
    """Declared secret type. Structured types enforce fixed key shapes."""

    @model_validator(mode="after")
    def validate_keys(cls, v):
        validate_registry_secret_invariants(
            name=v.name,
            keys=v.keys,
            optional_keys=v.optional_keys,
            secret_type=v.secret_type,
        )
        return v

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


class RegistryOAuthSecret(BaseModel):
    """OAuth secret for a provider."""

    type: Literal["oauth"] = Field(default="oauth", frozen=True)
    provider_id: str
    """The provider id of the secret."""
    grant_type: Literal["authorization_code", "client_credentials"]
    """The grant type for the OAuth secret."""
    optional: bool = False
    """Indicates if the OAuth secret is optional."""

    @computed_field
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

    def __hash__(self) -> int:
        """Custom hash implementation based on relevant fields."""
        return hash((self.type, self.provider_id, self.grant_type, self.optional))


# Custom validator to handle backward compatibility
def _validate_registry_secret_type(value: Any) -> Any:
    """Add backward compatibility for legacy RegistrySecret objects without 'type' field.

    This validator ensures that:
    1. Legacy custom secrets (with keys/optional_keys) get type="custom"
    2. Legacy OAuth secrets (names ending in '_oauth') get type="oauth"
    3. Other legacy secrets without clear type indicators will fail validation
    4. Modern secrets with explicit 'type' field are passed through unchanged
    """
    if isinstance(value, (SDKRegistrySecret, SDKRegistryOAuthSecret)):
        # Convert untrusted SDK dataclass declarations to plain dicts so the
        # discriminated-union validation below always runs on the result; never
        # return the dataclass directly or bypass validation via model_construct.
        return value.model_dump()
    if isinstance(value, dict) and "type" not in value:
        if "keys" in value or "optional_keys" in value:
            # Legacy custom secret with keys - set type to "custom"
            value = {**value, "type": "custom"}
        elif value.get("name", "").endswith("_oauth"):
            # Legacy OAuth secret - extract provider_id and set defaults
            provider_id = value["name"].replace("_oauth", "")
            value = {
                **value,
                "type": "oauth",
                "provider_id": provider_id,
                "grant_type": "authorization_code",  # Default grant type for legacy
            }
        # Note: We deliberately don't add a fallback 'else' clause here.
        # Legacy secrets that don't fit either pattern should fail validation
        # to maintain data integrity. This forces proper migration.
    return value


# Tagged union with backward compatibility
#
# CRITICAL ORDERING: Field() must come BEFORE BeforeValidator() because:
# 1. Pydantic processes Annotated metadata RIGHT-TO-LEFT for BeforeValidators
# 2. BeforeValidator (rightmost) runs FIRST, adding the "type" field to legacy data
# 3. Field(discriminator="type") runs SECOND, using the now-present "type" field
# 4. If reversed, Field() would run first and fail because "type" doesn't exist yet
type RegistrySecretType = Annotated[
    RegistrySecret | RegistryOAuthSecret,
    Field(discriminator="type"),  # ← Runs second: needs "type" field
    BeforeValidator(_validate_registry_secret_type),  # ← Runs first: adds "type" field
]
RegistrySecretTypeValidator: TypeAdapter[RegistrySecretType] = TypeAdapter(
    RegistrySecretType
)
