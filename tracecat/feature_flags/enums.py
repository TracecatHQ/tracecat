"""Feature flag identifiers used for controlled engineering rollouts.

Boundary note:
- ``workflow-concurrency-limits`` gates tier and organization concurrency
  enforcement only (workflow permits, action permits, and per-workflow action
  execution budget).
- Engine backpressure controls are independent and always on:
  ``TRACECAT__CHILD_WORKFLOW_DISPATCH_WINDOW`` and
  ``TRACECAT__DSL_SCHEDULER_MAX_PENDING_TASKS``.
"""

from enum import StrEnum


class FeatureFlag(StrEnum):
    """Feature flag enum reserved for engineering rollouts."""

    AI_RANKING = "ai-ranking"
    WORKFLOW_CONCURRENCY_LIMITS = "workflow-concurrency-limits"
    AGENT_FS_PERSISTENCE = "agent-fs-persistence"
    # Read workspace sync pulls from one GitHub commit tarball instead of per-blob calls.
    WORKSPACE_SYNC_GITHUB_ARCHIVE = "workspace-sync-github-archive"
    # Ship the built-in content pack and its first-run setup on single-tenant deployments.
    BUILTIN_CONTENT_PACK = "builtin-content-pack"
    # Enable the event queue intake, coalescing, and relay pipeline.
    EVENT_QUEUE = "event-queue"
