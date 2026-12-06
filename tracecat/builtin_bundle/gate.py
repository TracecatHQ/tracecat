"""Run-time gate: hide inactive builtin skills, refuse unavailable builtin agents."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.auth.types import Role
from tracecat.builtin_bundle.evaluate import (
    builtin_agent,
    builtin_skill_slugs,
    connected_ids,
    evaluate_agent,
    inactive_skill_slugs,
    missing_slot_connections,
)
from tracecat.builtin_bundle.facts import BuiltinBundleFactsService
from tracecat.builtin_bundle.manifest import load_manifest
from tracecat.exceptions import TracecatValidationError


class BuiltinAgentUnavailableError(TracecatValidationError):
    """A builtin agent has a required slot with no active skill."""


async def gate_resolved_skills(
    session: AsyncSession,
    role: Role,
    *,
    preset_slug: str | None,
    resolved_skills: list[ResolvedSkillRef],
) -> list[ResolvedSkillRef]:
    """Filter a preset's resolved skills through the builtin bundle.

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
        return resolved_skills

    facts = await BuiltinBundleFactsService(session, role=role).connection_facts()
    hidden = inactive_skill_slugs(manifest, connected_ids(manifest, facts))
    visible = [ref for ref in resolved_skills if ref.skill_name not in hidden]
    if agent is None:
        return visible

    active = {ref.skill_name for ref in visible if ref.skill_name in builtin_skills}
    # The default-model check runs in the status view and before install; at
    # run time the preset's own model is used.
    status = evaluate_agent(manifest, agent, active, model_ready=True)
    if status.ready:
        return visible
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
