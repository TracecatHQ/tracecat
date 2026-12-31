from enum import StrEnum

DEFAULT_REGISTRY_ORIGIN = "tracecat_registry"
DEFAULT_REMOTE_REGISTRY_ORIGIN = "remote"
DEFAULT_LOCAL_REGISTRY_ORIGIN = "local"
REGISTRY_GIT_SSH_KEY_SECRET_NAME = "github-ssh-key"
"""Name of the SSH key secret for the registry."""


REGISTRY_REPOS_PATH: str = "/registry/repos"
"""Base path for repository-related endpoints"""

REGISTRY_ACTIONS_PATH: str = "/registry/actions"
"""Base path for action-related endpoints"""

PLATFORM_REGISTRY_NAMESPACE: str = "platform"
"""Storage namespace for platform-scoped registry artifacts (S3 prefix segment)."""

RESOURCE_TOOL_NAMESPACE: str = "resource"
"""Action namespace agents route to generated resource tools; never synced."""

PROTECTED_ACTION_NAMESPACES: frozenset[str] = frozenset({"ai", "core"})
"""Top-level namespaces where the built-in action always wins."""


def is_protected_action(action_name: str) -> bool:
    """Return whether a custom registry can't replace this built-in action."""
    return action_name.partition(".")[0] in PROTECTED_ACTION_NAMESPACES


REGISTRY_MCP_SERVER_NAME = "tracecat-registry"
LEGACY_REGISTRY_MCP_SERVER_NAME = "tracecat_registry"


def is_tracecat_registry_server_name(server_name: str) -> bool:
    """Return whether a server name routes to the built-in registry."""
    return (
        server_name in {REGISTRY_MCP_SERVER_NAME, LEGACY_REGISTRY_MCP_SERVER_NAME}
        or server_name.startswith(f"{REGISTRY_MCP_SERVER_NAME}-")
        or server_name.startswith(f"{LEGACY_REGISTRY_MCP_SERVER_NAME}_")
    )


def strip_tracecat_registry_server_prefix(tool_name: str) -> str:
    """Drop a leading built-in registry server segment from a tool name.

    Example: mcp__tracecat-registry__core__http_request -> core__http_request
    """
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        if len(parts) == 3 and is_tracecat_registry_server_name(parts[1]):
            return parts[2]
    if tool_name.startswith("mcp."):
        parts = tool_name.split(".", 2)
        if len(parts) == 3 and is_tracecat_registry_server_name(parts[1]):
            return parts[2]
    return tool_name


class ReservedToolNamespace(StrEnum):
    """Tool namespaces the trusted MCP server owns; never registry actions."""

    INTERNAL = "internal"
    RESOURCE = RESOURCE_TOOL_NAMESPACE


def reserved_tool_namespace(tool_name: str) -> ReservedToolNamespace | None:
    """Reserved namespace of a tool name in any spelling the trusted server routes.

    Example: mcp__tracecat-registry__resource__table__x__insert_row -> RESOURCE
    """
    routed = strip_tracecat_registry_server_prefix(tool_name)
    head, dot, _ = routed.replace("__", ".").partition(".")
    if not dot:
        return None
    try:
        return ReservedToolNamespace(head)
    except ValueError:
        return None
