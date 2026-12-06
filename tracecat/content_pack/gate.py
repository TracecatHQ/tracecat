"""Run-time gate: hide inactive builtin skills, refuse unavailable builtin agents."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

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


class BuiltinAgentUnavailableError(TracecatValidationError):
    """A builtin agent has a required slot with no active skill."""


@dataclass(frozen=True, slots=True)
class GatedSkills:
    """Workspace and library skills that remain visible after content pack gating."""

    resolved_skills: list[ResolvedSkillRef]
    library_skills: list[str]


def content_pack_stripped_tool_args(
    *,
    resolved_skills: Sequence[ResolvedSkillRef],
    library_skills: Sequence[str] = (),
) -> dict[str, list[str]]:
    """Return ``{action_name: [arg_names...]}`` to strip for bound content-pack skills."""
    names = {
        *(ref.skill_name for ref in resolved_skills),
        *library_skills,
    }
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
    library_skills: Sequence[str] = (),
) -> GatedSkills:
    """Filter a preset's workspace and library skills through the content pack.

    Applies to every agent: a custom agent that binds a builtin skill (whether
    from the library or forked into workspace skills) also loses it while that
    skill's connection isn't connected. Only builtin agents are refused. Custom
    skills are untouched, and a preset that uses no builtin skill and isn't a
    builtin agent costs no queries.

    Raises:
        BuiltinAgentUnavailableError: When a builtin agent has an empty
            required slot.
    """
    manifest = load_manifest()
    builtin_skills = builtin_skill_slugs(manifest)
    agent = builtin_agent(manifest, preset_slug) if preset_slug else None
    if (
        agent is None
        and not any(ref.skill_name in builtin_skills for ref in resolved_skills)
        and not any(slug in builtin_skills for slug in library_skills)
    ):
        return GatedSkills(
            resolved_skills=list(resolved_skills),
            library_skills=list(library_skills),
        )

    facts = await ContentPackFactsService(session, role=role).connection_facts()
    hidden = inactive_skill_slugs(manifest, connected_ids(manifest, facts))
    visible_resolved = [ref for ref in resolved_skills if ref.skill_name not in hidden]
    visible_library = [slug for slug in library_skills if slug not in hidden]
    if agent is None:
        return GatedSkills(
            resolved_skills=visible_resolved,
            library_skills=visible_library,
        )

    active = {
        ref.skill_name for ref in visible_resolved if ref.skill_name in builtin_skills
    } | {slug for slug in visible_library if slug in builtin_skills}
    # The default-model check runs in the status view and model resolution; here
    # we check only the skill slots.
    status = evaluate_agent(manifest, agent, active, model_ready=True)
    if status.ready:
        return GatedSkills(
            resolved_skills=visible_resolved,
            library_skills=visible_library,
        )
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
