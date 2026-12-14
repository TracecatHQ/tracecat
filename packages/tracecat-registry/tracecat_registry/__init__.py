"""Tracecat managed actions and integrations registry."""

__version__ = "1.0.0"
__pep440_version__ = "1.0.0"

from typing import TYPE_CHECKING

from tracecat_registry import types
from tracecat_registry import ctx as ctx
from tracecat_registry._internal import exceptions, registry, secrets
from tracecat_registry._internal.exceptions import (
    ActionIsInterfaceError,
    RegistryActionError,
    SecretNotFoundError,
)
from tracecat_registry._internal.logger import logger
from tracecat_registry._internal.secret_types import (
    RegistryOAuthSecret,
    RegistrySecret,
    RegistrySecretType,
)

if TYPE_CHECKING:
    from tracecat_registry._internal.models import RegistrySecretTypeValidator

# RegistrySecretTypeValidator is a Pydantic TypeAdapter (~75 ms of pydantic
# schema work). Keep it lazy so sandboxed actions never import pydantic unless
# they explicitly ask for the server-side validator.
_LAZY_MODEL_NAMES = frozenset({"RegistrySecretTypeValidator"})


def __getattr__(name: str) -> object:
    if name in _LAZY_MODEL_NAMES:
        from tracecat_registry._internal import models

        # getattr: the name is only known at runtime (PEP 562 lazy export).
        return getattr(models, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "registry",
    "ctx",
    "types",
    "RegistrySecret",
    "logger",
    "RegistryOAuthSecret",
    "RegistrySecretType",
    "RegistrySecretTypeValidator",
    "secrets",
    "exceptions",
    "RegistryActionError",
    "ActionIsInterfaceError",
    "SecretNotFoundError",
]
