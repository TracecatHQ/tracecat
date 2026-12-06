"""Run-time gate: hide inactive builtin skills, refuse unavailable builtin agents."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.auth.types import Role
from tracecat.content_pack.evaluate import (
    builtin_agent,
    builtin_skill_slugs,
    connected_ids,
    evaluate_agent,
    inactive_skill_connections,
    inactive_skill_slugs,
    missing_slot_connections,
    stripped_skill_tool_args,
)
from tracecat.content_pack.facts import ContentPackFactsService
from tracecat.content_pack.manifest import load_manifest
from tracecat.exceptions import TracecatValidationError
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT


class BuiltinAgentUnavailableError(TracecatValidationError):
    """A builtin agent has a required slot with no active skill."""


def content_pack_stripped_tool_args(
    *,
    resolved_skills: Sequence[ResolvedSkillRef],
) -> dict[str, list[str]]:
    """Return ``{action_name: [arg_names...]}`` to strip for bound content-pack skills."""
    names = {ref.skill_name for ref in resolved_skills}
    if not names:
        return {}
    return stripped_skill_tool_args(load_manifest(), names)


async def inactive_builtin_skill_connections(
    session: AsyncSession,
    role: Role,
    *,
    skill_names: Iterable[str],
) -> dict[str, str]:
    """Map inactive builtin skills in ``skill_names`` to their required vendor name.

    Uses the exact same manifest and connection evaluation as
    :func:`gate_resolved_skills`. Costs no queries when none of
    ``skill_names`` are builtin skills.
    """
    manifest = load_manifest()
    builtin_skills = builtin_skill_slugs(manifest)
    relevant = {name for name in skill_names if name in builtin_skills}
    if not relevant:
        return {}
    facts = await ContentPackFactsService(session, role=role).connection_facts()
    inactive = inactive_skill_connections(manifest, connected_ids(manifest, facts))
    return {slug: inactive[slug] for slug in relevant if slug in inactive}


async def gate_resolved_skills(
    session: AsyncSession,
    role: Role,
    *,
    preset_slug: str | None,
    resolved_skills: list[ResolvedSkillRef],
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> list[ResolvedSkillRef]:
    """Filter a preset's workspace skills through the content pack.

    Applies to every agent: a custom agent that binds a builtin skill also
    loses it while that skill's connection isn't connected. Only builtin agents
    are refused. Custom skills are untouched, and a preset that uses no builtin
    skill and isn't a builtin agent costs no queries.

    Raises:
        BuiltinAgentUnavailableError: When a builtin agent has an empty
            required slot.
    """
    manifest = load_manifest()
    builtin_skills = builtin_skill_slugs(manifest)
    agent = builtin_agent(manifest, preset_slug) if preset_slug else None
    if agent is None and not any(
        ref.skill_name in builtin_skills for ref in resolved_skills
    ):
        return list(resolved_skills)

    facts = await ContentPackFactsService(session, role=role).connection_facts(
        environment=environment
    )
    hidden = inactive_skill_slugs(manifest, connected_ids(manifest, facts))
    visible_resolved = [ref for ref in resolved_skills if ref.skill_name not in hidden]
    if agent is None:
        return visible_resolved

    active = {
        ref.skill_name for ref in visible_resolved if ref.skill_name in builtin_skills
    }
    # The default-model check runs in the status view and model resolution; here
    # we check only the skill slots.
    status = evaluate_agent(manifest, agent, active, model_ready=True)
    if status.ready:
        return visible_resolved
    missing = missing_slot_connections(status)
    # The API error handler returns only the message, so it names the tools.
    needs = " and ".join(" or ".join(names) for names in missing.values())
    raise BuiltinAgentUnavailableError(
        f"{agent.name} is unavailable: connect {needs} to use it",
        detail={
            "code": "builtin_agent_unavailable",
            "agent": agent.slug,
            "missing_slots": missing,
        },
    )
