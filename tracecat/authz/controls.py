import asyncio
import functools
import inspect
import re
from collections.abc import Callable, Coroutine, Iterable
from fnmatch import fnmatch
from typing import Any, Protocol, TypeVar, cast, runtime_checkable

from tracecat.auth.types import Role
from tracecat.authz.scopes import DEPRECATED_SYNC_SCOPES, SYNC_REPLACEMENT_SCOPES
from tracecat.contexts import ctx_role
from tracecat.exceptions import ScopeDeniedError, TracecatAuthorizationError
from tracecat.logger import logger

T = TypeVar("T", bound=Callable[..., Coroutine[Any, Any, Any] | Any])

# Regex for validating scope strings: lowercase alphanumeric with : _ . - and *
# Only * is allowed as wildcard, no ? or [] patterns
SCOPE_PATTERN = re.compile(r"^[a-z0-9:_.*-]+$")

# Scope implication: an "update" grant implicitly satisfies a "read" requirement
# on the same resource. This reflects the logical invariant that you cannot update
# a resource without being able to read it. No other actions imply each other.
_ACTION_IMPLIES: dict[str, frozenset[str]] = {
    "update": frozenset({"read"}),
}


def _attach_wrapped_signature(
    wrapper: Callable[..., Any], wrapped: Callable[..., Any]
) -> None:
    """Attach a concrete signature so FastAPI can resolve endpoint annotations."""
    try:
        signature = inspect.signature(wrapped, eval_str=True)
    except (NameError, TypeError, ValueError):
        signature = inspect.signature(wrapped)
    cast(Any, wrapper).__signature__ = signature


def validate_scope_string(scope: str) -> bool:
    """Validate that a scope string follows the allowed format.

    Rules:
    - Lowercase alphanumeric characters
    - Allowed special characters: : _ . - *
    - Only * is allowed as wildcard (no ? or [] patterns)
    """
    return bool(SCOPE_PATTERN.match(scope))


def _implied_scopes(granted_scope: str) -> list[str]:
    """Derive additional scopes implied by a granted scope.

    For example, "integration:update" implies "integration:read" because
    you cannot update a resource without reading it.

    Only applies to scopes without wildcards whose final segment has an
    entry in _ACTION_IMPLIES.
    """
    if "*" in granted_scope:
        return []
    parts = granted_scope.rsplit(":", maxsplit=1)
    if len(parts) != 2:
        return []
    prefix, action = parts
    implied_actions = _ACTION_IMPLIES.get(action)
    if not implied_actions:
        return []
    return [f"{prefix}:{implied}" for implied in implied_actions]


def scope_matches(granted_scope: str, required_scope: str) -> bool:
    """Check if a granted scope (potentially with wildcards) matches a required scope.

    Uses fnmatch-style matching with only * as the wildcard character.
    * matches any sequence of characters.

    Scope implication: ``update`` on a resource implicitly satisfies a ``read``
    requirement on the same resource (e.g. ``workflow:update`` satisfies
    ``workflow:read``).

    Args:
        granted_scope: A scope that was granted (may contain wildcards)
        required_scope: A scope that is required (should be exact, no wildcards)

    Returns:
        True if the granted scope matches the required scope

    Examples:
        scope_matches("workflow:*", "workflow:read") -> True
        scope_matches("workflow:read", "workflow:read") -> True
        scope_matches("workflow:update", "workflow:read") -> True
        scope_matches("action:core.*:execute", "action:core.http_request:execute") -> True
        scope_matches("action:*:execute", "action:tools.okta.list_users:execute") -> True
        scope_matches("*", "anything:here") -> True
    """
    if granted_scope == "*":
        # Global wildcard matches everything
        return True

    if "*" not in granted_scope:
        # Exact match or implication check
        if granted_scope == required_scope:
            return True
        return required_scope in _implied_scopes(granted_scope)

    # Use fnmatch for wildcard matching (avoids regex backtracking issues)
    return fnmatch(required_scope, granted_scope)


def has_scope(user_scopes: frozenset[str], required_scope: str) -> bool:
    """Check if a user has a required scope.

    Args:
        user_scopes: The set of scopes granted to the user
        required_scope: The scope required for the operation

    Returns:
        True if any granted scope matches the required scope
    """
    return any(scope_matches(granted, required_scope) for granted in user_scopes)


def has_all_scopes(user_scopes: frozenset[str], required_scopes: set[str]) -> bool:
    """Check if a user has all required scopes.

    Args:
        user_scopes: The set of scopes granted to the user
        required_scopes: The scopes required for the operation

    Returns:
        True if all required scopes are satisfied
    """
    return all(has_scope(user_scopes, scope) for scope in required_scopes)


def has_any_scope(user_scopes: frozenset[str], required_scopes: set[str]) -> bool:
    """Check if a user has any of the required scopes.

    Args:
        user_scopes: The set of scopes granted to the user
        required_scopes: The scopes, any of which satisfies the requirement

    Returns:
        True if at least one required scope is satisfied
    """
    return any(has_scope(user_scopes, scope) for scope in required_scopes)


def can_grant_scope(caller_scopes: frozenset[str], scope_name: str) -> bool:
    """Return whether a caller holding ``caller_scopes`` may grant ``scope_name``.

    A deprecated Git sync scope counts as held when the caller holds both scopes
    that replaced it, so admins can assign migrated roles without handing out
    access they lack. ``workspace:member:invite`` counts as held with
    ``org:member:invite``, which every check of it also accepts.
    """
    if has_scope(caller_scopes, scope_name):
        return True
    if scope_name == "workspace:member:invite":
        return has_scope(caller_scopes, "org:member:invite")
    return scope_name in DEPRECATED_SYNC_SCOPES and all(
        has_scope(caller_scopes, replacement) for replacement in SYNC_REPLACEMENT_SCOPES
    )


def ensure_can_grant_scopes(
    caller_scopes: frozenset[str], scope_names: Iterable[str]
) -> None:
    """Reject grants containing scopes the caller does not hold.

    Canonical scope-ceiling policy. Every role-grant producer must call this,
    including invitations, so a grant can never exceed the granter's own scopes.

    Takes resolved scopes rather than a Role so callers must decide explicitly
    whether to pass live or cached state; grant decisions must pass live state.

    Raises:
        TracecatAuthorizationError: If any scope is outside the caller's ceiling.
    """
    denied = sorted(
        {name for name in scope_names if not can_grant_scope(caller_scopes, name)}
    )
    if denied:
        raise TracecatAuthorizationError(
            "Cannot grant scopes not held by the caller: " + ", ".join(denied)
        )


def get_missing_scopes(
    user_scopes: frozenset[str], required_scopes: set[str]
) -> set[str]:
    """Get the scopes that are required but not granted.

    Args:
        user_scopes: The set of scopes granted to the user
        required_scopes: The scopes required for the operation

    Returns:
        Set of scopes that are not satisfied
    """
    return {scope for scope in required_scopes if not has_scope(user_scopes, scope)}


@runtime_checkable
class HasRole(Protocol):
    """Protocol for services that have a role attribute."""

    role: Role


def check_scopes(
    role: Role | None,
    *scopes: str,
    require_all: bool = True,
) -> None:
    """Assert that ``role`` holds the required scope(s), or raise.

    Shared scope-enforcement used both by the ``require_scope`` decorator and by
    imperative call sites where the role is only available at call time (e.g. an
    MCP tool that resolves a workspace role before invoking a shared service
    method that is intentionally left unscoped).

    When ``role`` is ``None`` the role is taken from the current request context
    (``ctx_role``), matching the decorator's implicit behavior.

    Platform superusers (``"*"`` scope) bypass all checks.

    Args:
        role: The role to check. If ``None``, falls back to ``ctx_role.get()``.
        *scopes: The scope(s) required for access.
        require_all: If True (default), all scopes must be present. If False,
            any one of the scopes is sufficient.

    Raises:
        ScopeDeniedError: If the role doesn't have the required scope(s).
    """
    required = set(scopes)
    if not required:
        return

    role = role or ctx_role.get()
    if role is None:
        raise ScopeDeniedError(
            required_scopes=list(required), missing_scopes=list(required)
        )

    user_scopes = role.scopes
    if user_scopes is None:
        raise ScopeDeniedError(
            required_scopes=list(required), missing_scopes=list(required)
        )

    # Platform superuser has "*" scope - bypass all checks
    if "*" in user_scopes:
        return

    if require_all:
        missing = get_missing_scopes(user_scopes, required)
        if missing:
            logger.warning(
                "Scope check failed - missing required scopes",
                required_scopes=list(required),
                missing_scopes=list(missing),
            )
            raise ScopeDeniedError(
                required_scopes=list(required),
                missing_scopes=list(missing),
            )
    else:
        if not has_any_scope(user_scopes, required):
            logger.warning(
                "Scope check failed - none of required scopes present",
                required_scopes=list(required),
            )
            raise ScopeDeniedError(
                required_scopes=list(required),
                missing_scopes=list(required),
            )

    logger.debug("Scope check passed", required_scopes=list(required))


# =============================================================================
# Scope-based Authorization Decorator
# =============================================================================


def require_action_scope(action_key: str) -> None:
    """Check if the current user has permission to execute a specific action.

    This function checks the context scopes against the required action scope.
    The required scope is `action:{action_key}:execute`.

    Scope matching supports wildcards:
    - `action:*:execute` → any action (Admin)
    - `action:core.*:execute` → core actions (Editor)
    - `action:tools.okta.*:execute` → okta actions (custom role)
    - `action:tools.okta.list_users:execute` → specific action

    Args:
        action_key: The action key (e.g., "core.http_request", "tools.okta.list_users")

    Raises:
        ScopeDeniedError: If the user doesn't have permission to execute the action
    """
    role = ctx_role.get()
    if role is None:
        raise ScopeDeniedError(
            required_scopes=[f"action:{action_key}:execute"],
            missing_scopes=[f"action:{action_key}:execute"],
        )
    user_scopes = role.scopes
    if user_scopes is None:
        raise ScopeDeniedError(
            required_scopes=[f"action:{action_key}:execute"],
            missing_scopes=[f"action:{action_key}:execute"],
        )

    # Platform superuser has "*" scope - bypass all checks
    if "*" in user_scopes:
        return

    required_scope = f"action:{action_key}:execute"

    if not has_scope(user_scopes, required_scope):
        logger.warning(
            "Action scope check failed",
            action_key=action_key,
            required_scope=required_scope,
        )
        raise ScopeDeniedError(
            required_scopes=[required_scope],
            missing_scopes=[required_scope],
        )

    logger.debug(
        "Action scope check passed",
        action_key=action_key,
        required_scope=required_scope,
    )


def require_scope(*scopes: str, require_all: bool = True) -> Callable[[T], T]:
    """Decorator that requires specific scopes to access an endpoint or method.

    This decorator checks the current request's scopes (from ctx_role.get().scopes)
    against the required scopes. Platform superusers with the "*" scope bypass all checks.

    Args:
        *scopes: The scope(s) required for access (e.g., "workflow:read", "org:member:invite")
        require_all: If True (default), all scopes must be present.
                    If False, any one of the scopes is sufficient.

    Raises:
        ScopeDeniedError: If the user doesn't have the required scope(s)

    Examples:
        # Single scope required
        @require_scope("workflow:create")
        async def create_workflow(...):
            ...

        # Multiple scopes, all required
        @require_scope("workflow:read", "workflow:execute")
        async def execute_workflow(...):
            ...

        # Multiple scopes, any one sufficient
        @require_scope("org:admin", "workspace:admin", require_all=False)
        async def admin_operation(...):
            ...
    """
    required = set(scopes)

    def decorator(fn: T) -> T:
        if asyncio.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                method_role = (
                    args[0].role if args and isinstance(args[0], HasRole) else None
                )
                if method_role is None and isinstance(role := kwargs.get("role"), Role):
                    method_role = role
                check_scopes(method_role, *required, require_all=require_all)
                return await fn(*args, **kwargs)

            _attach_wrapped_signature(async_wrapper, fn)
            return cast(T, async_wrapper)

        else:

            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                method_role = (
                    args[0].role if args and isinstance(args[0], HasRole) else None
                )
                if method_role is None and isinstance(role := kwargs.get("role"), Role):
                    method_role = role
                check_scopes(method_role, *required, require_all=require_all)
                return fn(*args, **kwargs)

            _attach_wrapped_signature(wrapper, fn)
            return cast(T, wrapper)

    return decorator
