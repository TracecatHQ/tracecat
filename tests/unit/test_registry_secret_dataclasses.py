"""Tests for dataclass-based registry secret declarations and server-side parity."""

from __future__ import annotations

import ast
import dataclasses
import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import pytest
from pydantic import BaseModel, HttpUrl, ValidationError
from pydantic_core import to_jsonable_python
from tracecat_registry import (
    RegistryOAuthSecret,
    RegistrySecret,
    RegistrySecretType,
    registry,
)
from tracecat_registry._internal.annotations import HTTP_URL, HttpUrlMarker
from tracecat_registry._internal.models import (
    RegistryOAuthSecret as PydanticRegistryOAuthSecret,
)
from tracecat_registry._internal.models import (
    RegistrySecret as PydanticRegistrySecret,
)
from tracecat_registry._internal.models import (
    RegistrySecretTypeValidator,
)
from typing_extensions import Doc

from tracecat.registry.actions.schemas import RegistryActionInterface
from tracecat.registry.repository import RegisterKwargs, generate_model_from_function
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    RegistryVersionManifestAction,
    registry_manifest_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_FORBIDDEN_SERVER_SDK_NAMES = frozenset(
    {
        "RegistrySecret",
        "RegistryOAuthSecret",
        "RegistrySecretType",
        "RegistrySecretTypeValidator",
    }
)
_FORBIDDEN_BUILTIN_MODEL_NAMES = frozenset(
    {
        "RegistrySecret",
        "RegistryOAuthSecret",
        "RegistrySecretType",
    }
)


def _run_fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )


class TestDataclassSemanticsAndLazyPydantic:
    """SDK secret declarations stay lightweight, frozen, slotted, and pydantic-free."""

    def test_dataclasses_are_frozen_slotted_and_kw_only(self) -> None:
        secret = RegistrySecret(name="api", keys=["API_KEY"])
        oauth = RegistryOAuthSecret(
            provider_id="slack", grant_type="authorization_code"
        )

        assert dataclasses.is_dataclass(secret)
        assert dataclasses.is_dataclass(oauth)
        assert not hasattr(secret, "__dict__")
        assert not hasattr(oauth, "__dict__")

        with pytest.raises(dataclasses.FrozenInstanceError):
            secret.name = "other"  # ty: ignore[invalid-assignment] -- testing frozen dataclass enforcement
        with pytest.raises(dataclasses.FrozenInstanceError):
            oauth.optional = True  # ty: ignore[invalid-assignment] -- testing frozen dataclass enforcement

        with pytest.raises(TypeError):
            RegistrySecret("api")  # ty: ignore[too-many-positional-arguments, missing-argument] -- testing kw-only enforcement
        with pytest.raises(TypeError):
            RegistryOAuthSecret("slack", "authorization_code")  # ty: ignore[too-many-positional-arguments, missing-argument] -- testing kw-only enforcement

    def test_exported_union_alias_matches_sdk_dataclasses(self) -> None:
        assert RegistrySecretType.__value__ == (RegistrySecret | RegistryOAuthSecret)

    def test_key_lists_are_copied_on_init_and_model_dump(self) -> None:
        keys = ["API_KEY"]
        optional_keys = ["REGION"]
        secret = RegistrySecret(name="api", keys=keys, optional_keys=optional_keys)

        keys.append("MUTATED")
        optional_keys.append("MUTATED")
        assert secret.keys == ["API_KEY"]
        assert secret.optional_keys == ["REGION"]

        dump_a = secret.model_dump()
        dump_b = secret.model_dump()
        dump_a["keys"].append("LEAKED")
        dump_a["optional_keys"].append("LEAKED")
        assert secret.keys == ["API_KEY"]
        assert secret.optional_keys == ["REGION"]
        assert dump_b["keys"] == ["API_KEY"]
        assert dump_b["optional_keys"] == ["REGION"]

    def test_explicit_hash_matches_pydantic_models(self) -> None:
        cases = [
            (
                RegistrySecret(name="api", keys=["KEY_A", "KEY_B"]),
                PydanticRegistrySecret(name="api", keys=["KEY_A", "KEY_B"]),
            ),
            (
                RegistrySecret(name="api", keys=[]),
                PydanticRegistrySecret(name="api", keys=[]),
            ),
            (
                RegistrySecret(
                    name="mtls",
                    keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                    optional=True,
                    secret_type="mtls",
                ),
                PydanticRegistrySecret(
                    name="mtls",
                    keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                    optional=True,
                    secret_type="mtls",
                ),
            ),
            (
                RegistryOAuthSecret(
                    provider_id="slack",
                    grant_type="client_credentials",
                    optional=True,
                ),
                PydanticRegistryOAuthSecret(
                    provider_id="slack",
                    grant_type="client_credentials",
                    optional=True,
                ),
            ),
        ]
        for sdk_obj, pydantic_obj in cases:
            assert hash(sdk_obj) == hash(pydantic_obj)
            assert len({sdk_obj, sdk_obj}) == 1

    def test_sdk_declarations_and_panther_import_load_no_pydantic(self) -> None:
        code = """
import sys
from tracecat_registry import (
    RegistryOAuthSecret,
    RegistrySecret,
    RegistrySecretType,
    registry,
)
import tracecat_registry.integrations.panther
import tracecat_registry.integrations.microsoft_entra
import tracecat_registry.integrations.servicenow
import tracecat_registry.core.ssh
import tracecat_registry.core.email

custom = RegistrySecret(name="custom_api", keys=["API_KEY"], optional_keys=["OPT"])
mtls = RegistrySecret(
    name="mtls",
    keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
    optional=True,
    secret_type="mtls",
)
ca_cert = RegistrySecret(
    name="ca_cert",
    keys=["CA_CERTIFICATE"],
    optional=True,
    secret_type="ca_cert",
)
ssh_key = RegistrySecret(name="ssh", keys=["PRIVATE_KEY"], secret_type="ssh_key")
oauth = RegistryOAuthSecret(provider_id="slack", grant_type="authorization_code")

@registry.register(
    namespace="test",
    description="pydantic-free registration",
    secrets=[custom, mtls, ca_cert, ssh_key, oauth],
)
def sample_action() -> None:
    return None

assert oauth.name == "slack_oauth"
assert oauth.token_name == "SLACK_USER_TOKEN"
assert hash(custom) == hash(RegistrySecret(name="custom_api", keys=["API_KEY"], optional_keys=["OPT"]))
assert hash(oauth) == hash(RegistryOAuthSecret(provider_id="slack", grant_type="authorization_code"))
assert "pydantic" not in sys.modules, "pydantic was imported"
assert "tracecat_registry._internal.models" not in sys.modules, "models was imported"
"""
        proc = _run_fresh_python(code)
        assert proc.returncode == 0, proc.stderr

    def test_core_http_secrets_are_sdk_dataclasses_matching_action_metadata(
        self,
    ) -> None:
        from tracecat_registry.core import http

        assert isinstance(http.mtls_secret, RegistrySecret)
        assert isinstance(http.ca_cert_secret, RegistrySecret)
        expected = [http.mtls_secret.model_dump(), http.ca_cert_secret.model_dump()]
        assert (
            getattr(http.http_request, "__tracecat_udf_kwargs")["secrets"] == expected
        )
        assert getattr(http.http_poll, "__tracecat_udf_kwargs")["secrets"] == expected


class TestValidationAndCoercionParity:
    """Plain-Python checks and Pydantic fallback preserve existing validation rules."""

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"name": "UPPERCASE", "keys": ["KEY"]},
            {"name": "", "keys": ["KEY"]},
            {"name": "slack_oauth", "keys": ["KEY"]},
            {"name": "no_keys"},
            {"name": "bad_key", "keys": [""]},
            {"name": "bad_opt_key", "optional_keys": ["!!!"]},
            {"name": "bad_type", "keys": ["KEY"], "type": "oauth"},
            {"name": "bad_secret_type", "keys": ["KEY"], "secret_type": "bogus"},
            {"name": "ssh", "keys": ["WRONG"], "secret_type": "ssh_key"},
            {
                "name": "ssh",
                "keys": ["PRIVATE_KEY"],
                "optional_keys": ["EXTRA"],
                "secret_type": "ssh_key",
            },
            {"name": "mtls", "keys": ["TLS_CERTIFICATE"], "secret_type": "mtls"},
            {
                "name": "mtls",
                "keys": ["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                "optional_keys": ["EXTRA"],
                "secret_type": "mtls",
            },
            {"name": "ca", "keys": ["WRONG"], "secret_type": "ca_cert"},
            {
                "name": "ca",
                "keys": ["CA_CERTIFICATE"],
                "optional_keys": ["EXTRA"],
                "secret_type": "ca_cert",
            },
        ],
    )
    def test_invalid_custom_secret_raises_same_validation_error_as_pydantic(
        self, kwargs: dict[str, object]
    ) -> None:
        with pytest.raises(ValidationError) as pydantic_exc:
            PydanticRegistrySecret(**kwargs)  # ty: ignore[invalid-argument-type] -- testing invalid inputs
        with pytest.raises(ValidationError) as sdk_exc:
            RegistrySecret(**kwargs)  # ty: ignore[invalid-argument-type] -- testing invalid inputs

        assert [e["type"] for e in sdk_exc.value.errors()] == [
            e["type"] for e in pydantic_exc.value.errors()
        ]
        assert [e["loc"] for e in sdk_exc.value.errors()] == [
            e["loc"] for e in pydantic_exc.value.errors()
        ]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"provider_id": "slack", "grant_type": "implicit"},
            {"provider_id": 123, "grant_type": "authorization_code"},
            {
                "type": "custom",
                "provider_id": "slack",
                "grant_type": "authorization_code",
            },
        ],
    )
    def test_invalid_oauth_secret_raises_same_validation_error_as_pydantic(
        self, kwargs: dict[str, object]
    ) -> None:
        with pytest.raises(ValidationError) as pydantic_exc:
            PydanticRegistryOAuthSecret(**kwargs)  # ty: ignore[invalid-argument-type] -- testing invalid inputs
        with pytest.raises(ValidationError) as sdk_exc:
            RegistryOAuthSecret(**kwargs)  # ty: ignore[invalid-argument-type] -- testing invalid inputs

        assert [e["type"] for e in sdk_exc.value.errors()] == [
            e["type"] for e in pydantic_exc.value.errors()
        ]
        assert [e["loc"] for e in sdk_exc.value.errors()] == [
            e["loc"] for e in pydantic_exc.value.errors()
        ]

    def test_coercion_falls_back_to_pydantic_and_matches_values(self) -> None:
        sdk_custom = RegistrySecret(
            name="api",
            keys=("KEY_A", "KEY_B"),  # ty: ignore[invalid-argument-type] -- testing tuple coercion
            optional="true",  # ty: ignore[invalid-argument-type] -- testing bool coercion
        )
        pyd_custom = PydanticRegistrySecret(
            name="api",
            keys=("KEY_A", "KEY_B"),
            optional="true",
        )
        assert sdk_custom.model_dump() == pyd_custom.model_dump()
        assert sdk_custom.keys == ["KEY_A", "KEY_B"]
        assert sdk_custom.optional is True

        sdk_oauth = RegistryOAuthSecret(
            provider_id="slack",
            grant_type="client_credentials",
            optional="1",  # ty: ignore[invalid-argument-type] -- testing bool coercion
        )
        pyd_oauth = PydanticRegistryOAuthSecret(
            provider_id="slack",
            grant_type="client_credentials",
            optional="1",
        )
        assert sdk_oauth.model_dump() == pyd_oauth.model_dump()
        assert sdk_oauth.optional is True

    def test_mtls_accepts_keys_in_either_order(self) -> None:
        secret = RegistrySecret(
            name="mtls",
            keys=["TLS_PRIVATE_KEY", "TLS_CERTIFICATE"],
            secret_type="mtls",
        )
        assert secret.keys == ["TLS_PRIVATE_KEY", "TLS_CERTIFICATE"]


class TestCompatibilityShimsParity:
    """Every compatibility shim delegates to Pydantic and matches its behavior."""

    def test_custom_secret_shims_match_pydantic(self) -> None:
        sdk = RegistrySecret(
            name="api",
            keys=["API_KEY"],
            optional_keys=["API_REGION"],
            optional=True,
        )
        pyd = PydanticRegistrySecret(
            name="api",
            keys=["API_KEY"],
            optional_keys=["API_REGION"],
            optional=True,
        )

        # model_dump & model_dump_json
        assert sdk.model_dump() == pyd.model_dump()
        assert sdk.model_dump(mode="json") == pyd.model_dump(mode="json")
        assert sdk.model_dump(exclude={"optional"}) == pyd.model_dump(
            exclude={"optional"}
        )
        assert sdk.model_dump(include={"name", "keys"}) == pyd.model_dump(
            include={"name", "keys"}
        )
        assert sdk.model_dump(exclude_none=True) == pyd.model_dump(exclude_none=True)
        assert sdk.model_dump(exclude_defaults=True) == pyd.model_dump(
            exclude_defaults=True
        )
        assert sdk.model_dump_json() == pyd.model_dump_json()
        assert sdk.model_dump_json(indent=2, exclude={"optional"}) == (
            pyd.model_dump_json(indent=2, exclude={"optional"})
        )

        # model_validate
        from_dict = RegistrySecret.model_validate({"name": "api", "keys": ("API_KEY",)})
        assert isinstance(from_dict, RegistrySecret)
        assert from_dict == RegistrySecret(name="api", keys=["API_KEY"])

        from_sdk = RegistrySecret.model_validate(sdk)
        assert isinstance(from_sdk, RegistrySecret)
        assert from_sdk == sdk

        from_pyd = RegistrySecret.model_validate(pyd)
        assert isinstance(from_pyd, RegistrySecret)
        assert from_pyd == sdk

        from_attrs = RegistrySecret.model_validate(
            SimpleNamespace(name="api", keys=["API_KEY"]),
            from_attributes=True,
        )
        assert isinstance(from_attrs, RegistrySecret)
        assert from_attrs == RegistrySecret(name="api", keys=["API_KEY"])

        # model_copy re-validates
        copied = sdk.model_copy(update={"optional": False, "keys": ("NEW_KEY",)})
        assert isinstance(copied, RegistrySecret)
        assert copied.optional is False
        assert copied.keys == ["NEW_KEY"]
        with pytest.raises(ValidationError):
            sdk.model_copy(update={"name": "INVALID"})
        with pytest.raises(ValidationError):
            sdk.model_copy(update={"secret_type": "ssh_key"})

        # model_fields & model_json_schema
        assert RegistrySecret.model_fields is PydanticRegistrySecret.model_fields
        assert sdk.model_fields is PydanticRegistrySecret.model_fields
        for mode in ("validation", "serialization"):
            assert RegistrySecret.model_json_schema(
                mode=mode
            ) == PydanticRegistrySecret.model_json_schema(mode=mode)

    def test_oauth_secret_shims_match_pydantic_and_include_name(self) -> None:
        sdk = RegistryOAuthSecret(
            provider_id="github",
            grant_type="client_credentials",
            optional=True,
        )
        pyd = PydanticRegistryOAuthSecret(
            provider_id="github",
            grant_type="client_credentials",
            optional=True,
        )

        # OAuth dump includes computed `name`
        assert sdk.model_dump() == {
            "type": "oauth",
            "provider_id": "github",
            "grant_type": "client_credentials",
            "optional": True,
            "name": "github_oauth",
        }
        assert sdk.model_dump() == pyd.model_dump()
        assert sdk.model_dump(mode="json") == pyd.model_dump(mode="json")
        assert sdk.model_dump(exclude={"name"}) == pyd.model_dump(exclude={"name"})
        assert sdk.model_dump(exclude_computed_fields=True) == pyd.model_dump(
            exclude_computed_fields=True
        )
        assert sdk.model_dump(exclude_defaults=True) == pyd.model_dump(
            exclude_defaults=True
        )

        assert sdk.model_dump_json() == pyd.model_dump_json()
        assert sdk.model_dump_json(exclude_computed_fields=True) == (
            pyd.model_dump_json(exclude_computed_fields=True)
        )

        # model_validate
        from_dict = RegistryOAuthSecret.model_validate(
            {"provider_id": "github", "grant_type": "authorization_code"}
        )
        assert isinstance(from_dict, RegistryOAuthSecret)
        assert from_dict.name == "github_oauth"
        assert from_dict.token_name == "GITHUB_USER_TOKEN"

        from_sdk_strict = RegistryOAuthSecret.model_validate(sdk, extra="forbid")
        assert isinstance(from_sdk_strict, RegistryOAuthSecret)
        assert from_sdk_strict == sdk

        # model_copy re-validates
        copied = sdk.model_copy(update={"grant_type": "authorization_code"})
        assert isinstance(copied, RegistryOAuthSecret)
        assert copied.token_name == "GITHUB_USER_TOKEN"
        with pytest.raises(ValidationError):
            sdk.model_copy(update={"grant_type": "invalid"})

        # model_fields & model_json_schema
        assert (
            RegistryOAuthSecret.model_fields is PydanticRegistryOAuthSecret.model_fields
        )
        assert sdk.model_fields is PydanticRegistryOAuthSecret.model_fields
        for mode in ("validation", "serialization"):
            assert RegistryOAuthSecret.model_json_schema(
                mode=mode
            ) == PydanticRegistryOAuthSecret.model_json_schema(mode=mode)

    def test_model_dump_exclude_unset_matches_pydantic(self) -> None:
        sdk = RegistrySecret(name="ssh", keys=["PRIVATE_KEY"])
        pyd = PydanticRegistrySecret(name="ssh", keys=["PRIVATE_KEY"])

        assert sdk.model_dump(exclude_unset=True) == pyd.model_dump(exclude_unset=True)
        assert sdk.model_dump(exclude_unset=True) == {
            "name": "ssh",
            "keys": ["PRIVATE_KEY"],
        }
        assert sdk.model_dump_json(exclude_unset=True) == pyd.model_dump_json(
            exclude_unset=True
        )

        # Explicit default passed through model_validate or model_copy is preserved.
        validated = RegistrySecret.model_validate(
            {"name": "ssh", "keys": ["PRIVATE_KEY"], "secret_type": "custom"}
        )
        assert validated.model_dump(exclude_unset=True) == {
            "name": "ssh",
            "keys": ["PRIVATE_KEY"],
            "secret_type": "custom",
        }
        copied = sdk.model_copy(update={"secret_type": "custom"})
        assert copied.model_dump(exclude_unset=True) == {
            "name": "ssh",
            "keys": ["PRIVATE_KEY"],
            "secret_type": "custom",
        }

        sdk_oauth = RegistryOAuthSecret(
            provider_id="slack", grant_type="authorization_code"
        )
        pyd_oauth = PydanticRegistryOAuthSecret(
            provider_id="slack", grant_type="authorization_code"
        )
        assert sdk_oauth.model_dump(exclude_unset=True) == pyd_oauth.model_dump(
            exclude_unset=True
        )
        assert sdk_oauth.model_dump(
            exclude_unset=True, exclude_computed_fields=True
        ) == pyd_oauth.model_dump(exclude_unset=True, exclude_computed_fields=True)

        # Explicitly supplied defaults survive exclude_unset for both classes.
        sdk_explicit = RegistrySecret(
            name="api", keys=["KEY"], secret_type="custom", optional=False
        )
        pyd_explicit = PydanticRegistrySecret(
            name="api", keys=["KEY"], secret_type="custom", optional=False
        )
        assert sdk_explicit.model_dump(exclude_unset=True) == pyd_explicit.model_dump(
            exclude_unset=True
        )
        assert sdk_explicit.model_dump(exclude_unset=True) == {
            "name": "api",
            "keys": ["KEY"],
            "secret_type": "custom",
            "optional": False,
        }
        assert sdk_explicit.model_dump_json(
            exclude_unset=True
        ) == pyd_explicit.model_dump_json(exclude_unset=True)

        sdk_oauth_explicit = RegistryOAuthSecret(
            provider_id="slack",
            grant_type="authorization_code",
            type="oauth",
            optional=False,
        )
        pyd_oauth_explicit = PydanticRegistryOAuthSecret(
            provider_id="slack",
            grant_type="authorization_code",
            type="oauth",
            optional=False,
        )
        assert sdk_oauth_explicit.model_dump(
            exclude_unset=True
        ) == pyd_oauth_explicit.model_dump(exclude_unset=True)
        assert sdk_oauth_explicit.model_dump_json(
            exclude_unset=True
        ) == pyd_oauth_explicit.model_dump_json(exclude_unset=True)

        # Unknown or missing required kwargs raise TypeError.
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            RegistrySecret(name="api", keys=["KEY"], bogus=1)
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            RegistryOAuthSecret(
                provider_id="slack",
                grant_type="authorization_code",
                bogus=1,
            )
        with pytest.raises(TypeError, match="missing required"):
            RegistrySecret(keys=["KEY"])  # ty: ignore[missing-argument] -- testing missing required kwarg
        with pytest.raises(TypeError, match="missing required"):
            RegistryOAuthSecret(provider_id="slack")  # ty: ignore[missing-argument] -- testing missing required kwarg

    def test_oauth_round_trip_through_model_dump_and_name_check(self) -> None:
        secret = RegistryOAuthSecret(
            provider_id="example", grant_type="authorization_code"
        )
        rebuilt = RegistryOAuthSecret(**secret.model_dump())
        assert rebuilt == secret
        assert rebuilt.name == "example_oauth"
        assert "name" not in {f.name for f in dataclasses.fields(RegistryOAuthSecret)}

        with pytest.raises(ValueError, match="does not match"):
            RegistryOAuthSecret(
                provider_id="example",
                grant_type="authorization_code",
                name="other_oauth",
            )

        proc = _run_fresh_python(
            """
import sys
from tracecat_registry import RegistryOAuthSecret

secret = RegistryOAuthSecret(provider_id="example", grant_type="authorization_code")
rebuilt = RegistryOAuthSecret(**secret.model_dump())
assert rebuilt == secret
assert "pydantic" not in sys.modules
"""
        )
        assert proc.returncode == 0, proc.stderr


class TestServerValidationLegacyAndManifests:
    """Server validator handles SDK dataclasses, legacy records, and manifests."""

    def test_validator_accepts_sdk_dataclasses_and_returns_pydantic_models(
        self,
    ) -> None:
        sdk_custom = RegistrySecret(name="panther", keys=["PANTHER_API_KEY"])
        sdk_oauth = RegistryOAuthSecret(
            provider_id="servicenow", grant_type="client_credentials"
        )

        validated_custom = RegistrySecretTypeValidator.validate_python(sdk_custom)
        validated_oauth = RegistrySecretTypeValidator.validate_python(sdk_oauth)

        assert isinstance(validated_custom, PydanticRegistrySecret)
        assert isinstance(validated_oauth, PydanticRegistryOAuthSecret)
        assert validated_custom.model_dump() == sdk_custom.model_dump()
        assert validated_oauth.model_dump() == sdk_oauth.model_dump()
        assert to_jsonable_python(validated_oauth) == sdk_oauth.model_dump()

    def test_legacy_untagged_records_and_omitted_vs_explicit_secret_type(self) -> None:
        legacy_custom = RegistrySecretTypeValidator.validate_python(
            {"name": "ssh_legacy", "keys": ["PRIVATE_KEY"]}
        )
        assert isinstance(legacy_custom, PydanticRegistrySecret)
        assert legacy_custom.type == "custom"
        assert legacy_custom.secret_type == "custom"
        assert "secret_type" not in legacy_custom.model_fields_set

        explicit_custom = RegistrySecretTypeValidator.validate_python(
            {
                "type": "custom",
                "name": "ssh_explicit",
                "keys": ["PRIVATE_KEY"],
                "secret_type": "custom",
            }
        )
        assert isinstance(explicit_custom, PydanticRegistrySecret)
        assert "secret_type" in explicit_custom.model_fields_set

        explicit_structured = RegistrySecretTypeValidator.validate_python(
            {
                "type": "custom",
                "name": "ssh_structured",
                "keys": ["PRIVATE_KEY"],
                "secret_type": "ssh_key",
            }
        )
        assert isinstance(explicit_structured, PydanticRegistrySecret)
        assert explicit_structured.secret_type == "ssh_key"
        assert "secret_type" in explicit_structured.model_fields_set

        legacy_oauth = RegistrySecretTypeValidator.validate_python(
            {"name": "slack_oauth"}
        )
        assert isinstance(legacy_oauth, PydanticRegistryOAuthSecret)
        assert legacy_oauth.type == "oauth"
        assert legacy_oauth.provider_id == "slack"
        assert legacy_oauth.grant_type == "authorization_code"
        assert legacy_oauth.name == "slack_oauth"
        assert legacy_oauth.model_dump()["name"] == "slack_oauth"

        with pytest.raises(ValidationError):
            RegistrySecretTypeValidator.validate_python({"name": "ambiguous"})

    def test_manifest_fingerprints_unchanged_between_sdk_and_pydantic(self) -> None:
        sdk_secrets = [
            RegistrySecret(name="api", keys=["API_KEY"], optional_keys=["BASE"]),
            RegistrySecret(
                name="mtls",
                keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                optional=True,
                secret_type="mtls",
            ),
            RegistryOAuthSecret(
                provider_id="microsoft_entra",
                grant_type="authorization_code",
            ),
        ]
        pydantic_secrets = [
            PydanticRegistrySecret(
                name="api", keys=["API_KEY"], optional_keys=["BASE"]
            ),
            PydanticRegistrySecret(
                name="mtls",
                keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
                optional=True,
                secret_type="mtls",
            ),
            PydanticRegistryOAuthSecret(
                provider_id="microsoft_entra",
                grant_type="authorization_code",
            ),
        ]

        @registry.register(
            namespace="tools.sample",
            description="Sample action",
            secrets=sdk_secrets,
        )
        def sample_udf() -> None:
            return None

        dumped_from_register = getattr(sample_udf, "__tracecat_udf_kwargs")["secrets"]

        def _make_manifest(secrets: object) -> RegistryVersionManifest:
            return RegistryVersionManifest(
                schema_version="1.0",
                actions={
                    "tools.sample.sample_udf": RegistryVersionManifestAction(
                        namespace="tools.sample",
                        name="sample_udf",
                        action_type="udf",
                        description="Sample action",
                        secrets=secrets,  # ty: ignore[invalid-argument-type] -- validated by Pydantic
                        interface=RegistryActionInterface(expects={}, returns=None),
                        implementation={
                            "type": "udf",
                            "url": "tracecat_registry",
                            "module": "tracecat_registry.integrations.sample",
                            "name": "sample_udf",
                        },
                    )
                },
            )

        fp_pydantic = registry_manifest_fingerprint(_make_manifest(pydantic_secrets))
        fp_from_register = registry_manifest_fingerprint(
            _make_manifest(dumped_from_register)
        )
        fp_from_sdk = registry_manifest_fingerprint(_make_manifest(sdk_secrets))

        assert fp_from_register == fp_pydantic
        assert fp_from_sdk == fp_pydantic


class TestImportBoundaries:
    """Guard the split between server Pydantic models and SDK dataclasses."""

    def test_tracecat_never_imports_sdk_secret_dataclasses(self) -> None:
        violations: list[str] = []
        for path in sorted((REPO_ROOT / "tracecat").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(REPO_ROOT)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    if node.module == "tracecat_registry":
                        bad = [
                            alias.name
                            for alias in node.names
                            if alias.name in _FORBIDDEN_SERVER_SDK_NAMES
                        ]
                        if bad:
                            violations.append(
                                f"{rel}:{node.lineno} imports {bad} from tracecat_registry "
                                "(use tracecat_registry._internal.models instead)"
                            )
                    elif node.module == "tracecat_registry._internal.secret_types":
                        violations.append(
                            f"{rel}:{node.lineno} imports from tracecat_registry._internal.secret_types "
                            "(use tracecat_registry._internal.models instead)"
                        )
                elif (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "tracecat_registry"
                    and node.attr in _FORBIDDEN_SERVER_SDK_NAMES
                ):
                    violations.append(
                        f"{rel}:{node.lineno} accesses tracecat_registry.{node.attr} "
                        "(use tracecat_registry._internal.models instead)"
                    )

        assert violations == []

    def test_builtin_actions_never_import_pydantic_secret_models(self) -> None:
        violations: list[str] = []
        registry_root = (
            REPO_ROOT / "packages" / "tracecat-registry" / "tracecat_registry"
        )
        for subdir in ("core", "integrations"):
            for path in sorted((registry_root / subdir).rglob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                rel = path.relative_to(REPO_ROOT)
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.ImportFrom)
                        and node.module == "tracecat_registry._internal.models"
                    ):
                        bad = [
                            alias.name
                            for alias in node.names
                            if alias.name in _FORBIDDEN_BUILTIN_MODEL_NAMES
                        ]
                        if bad:
                            violations.append(
                                f"{rel}:{node.lineno} imports {bad} from tracecat_registry._internal.models "
                                "(use tracecat_registry instead)"
                            )

        assert violations == []


class TestHttpUrlMarkerAndCoreHttp:
    """HTTP actions stay off pydantic at import time while keeping identical schemas."""

    def test_importing_core_http_loads_no_pydantic_or_pydantic_core(self) -> None:
        proc = _run_fresh_python(
            """
import sys
import tracecat_registry.core.http as http

assert "pydantic" not in sys.modules, "pydantic was imported"
assert "pydantic_core" not in sys.modules, "pydantic_core was imported"
assert http.http_request is not None
assert http.http_poll is not None
assert http.http_paginate is not None
"""
        )
        assert proc.returncode == 0, proc.stderr

    def test_http_actions_input_schemas_and_url_validation_match_main(self) -> None:
        from tracecat_registry.core import http

        # Reload simulates registry discovery reloading core.http without reloading
        # tracecat_registry._internal.annotations.
        reloaded = importlib.reload(http)
        assert isinstance(HTTP_URL, HttpUrlMarker)

        def _main_reference(
            url: Annotated[str, Doc("The destination of the HTTP request"), HttpUrl],
        ) -> None:
            return None

        ref_kwargs = RegisterKwargs(
            namespace="core",
            description="Reference action matching main's Annotated[str, Doc, HttpUrl]",
        )
        ref_model, _, _ = generate_model_from_function(_main_reference, ref_kwargs)
        expected_url_schema = ref_model.model_json_schema()["properties"]["url"]

        for fn in (reloaded.http_request, reloaded.http_poll, reloaded.http_paginate):
            kw = RegisterKwargs.model_validate(getattr(fn, "__tracecat_udf_kwargs"))
            model, _, _ = generate_model_from_function(fn, kw)
            url_field = model.model_fields["url"]
            assert HttpUrl in url_field.metadata
            assert not any(isinstance(m, HttpUrlMarker) for m in url_field.metadata)
            assert model.model_json_schema()["properties"]["url"] == expected_url_schema

            # Validated URL matches main's Annotated[str, Doc, HttpUrl] behavior.
            if fn is reloaded.http_request:
                for raw_url in ("https://a.com", "https://a.com/path?x=1"):
                    ref_val = ref_model.model_validate({"url": raw_url})
                    gen_val = model.model_validate({"url": raw_url, "method": "GET"})
                    assert gen_val.model_dump()["url"] == ref_val.model_dump()["url"]
                    assert (
                        gen_val.model_dump(mode="json")["url"]
                        == ref_val.model_dump(mode="json")["url"]
                    )

        # Verify BaseModel + HttpUrl direct reference still matches schema constraints.
        class _DirectRef(BaseModel):
            url: Annotated[str, Doc("The destination of the HTTP request"), HttpUrl]

        assert _DirectRef.model_json_schema()["properties"]["url"]["format"] == "uri"
        assert (
            expected_url_schema["format"] == "uri"
            and expected_url_schema["maxLength"] == 2083
            and expected_url_schema["minLength"] == 1
        )
