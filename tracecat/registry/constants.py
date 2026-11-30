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
