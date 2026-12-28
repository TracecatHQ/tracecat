"""Pure status computation for the content pack.

Every function here is a function of the manifest and facts read from the
workspace. Nothing is stored.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from tracecat.content_pack.manifest import (
    load_response_action_spec,
    skill_description,
    skill_tools,
)
from tracecat.content_pack.schemas import (
    AgentSlotRead,
    AgentStatusRead,
    CategoryRead,
    ConnectionAuthRead,
    ConnectionRead,
    ConnectionSettingRead,
    ContentPackRead,
    InstallStatusRead,
    ModelStatusRead,
    ResponseActionStatusRead,
    SkillStatusRead,
    TableStatusRead,
    WorkflowScheduleStatusRead,
    WorkflowStatusRead,
)
from tracecat.content_pack.types import (
    Connection,
    ConnectionFacts,
    ConnectionStatus,
    ContentPackAgent,
    ContentPackManifest,
    ContentPackWorkflow,
    OAuthAuth,
    SecretAuth,
)


def _auth_read(
    auth: SecretAuth | OAuthAuth, facts: ConnectionFacts
) -> ConnectionAuthRead:
    match auth:
        case SecretAuth():
            populated = facts.populated_secret_keys.get(auth.secret, frozenset())
            missing = [key for key in auth.keys if key not in populated]
            return ConnectionAuthRead(
                id=auth.id,
                name=auth.name,
                kind="secret",
                secret=auth.secret,
                keys=list(auth.keys),
                satisfied=not missing,
                missing_keys=missing,
            )
        case OAuthAuth():
            connected = auth.provider_id in facts.connected_oauth_providers
            return ConnectionAuthRead(
                id=auth.id,
                name=auth.name,
                kind="oauth",
                provider_id=auth.provider_id,
                satisfied=connected,
            )


def evaluate_connection(
    connection: Connection, facts: ConnectionFacts
) -> ConnectionRead:
    """Compute one connection's status.

    Connected means one auth alternative has every key populated and every
    required setting is set. A connection test is advisory and never counts.
    """
    auth = [_auth_read(alternative, facts) for alternative in connection.auth]
    settings: list[ConnectionSettingRead] = []
    variable = None
    if connection.settings is not None:
        variable = connection.settings.variable
        set_keys = facts.set_variable_keys.get(variable, frozenset())
        settings = [
            ConnectionSettingRead(
                key=setting.key,
                name=setting.name,
                required=setting.required,
                placeholder=setting.placeholder,
                is_set=setting.key in set_keys,
            )
            for setting in connection.settings.keys
        ]

    auth_ok = any(alternative.satisfied for alternative in auth)
    settings_ok = all(setting.is_set for setting in settings if setting.required)
    saved_anything = any(
        alternative.secret in facts.populated_secret_keys
        for alternative in auth
        if alternative.secret is not None
    ) or any(setting.is_set for setting in settings)
    if auth_ok and settings_ok:
        status = ConnectionStatus.CONNECTED
    elif auth_ok or saved_anything:
        status = ConnectionStatus.INCOMPLETE
    else:
        status = ConnectionStatus.NOT_CONNECTED
    return ConnectionRead(
        id=connection.id,
        name=connection.name,
        category=connection.category,
        namespace=connection.namespace,
        status=status,
        auth=auth,
        settings_variable=variable,
        settings=settings,
    )


def connected_ids(
    manifest: ContentPackManifest, facts: ConnectionFacts
) -> frozenset[str]:
    """Return the IDs of connections that are connected."""
    return frozenset(
        connection.id
        for connection in manifest.connections
        if evaluate_connection(connection, facts).status == ConnectionStatus.CONNECTED
    )


def active_skill_slugs(
    manifest: ContentPackManifest, connected: frozenset[str]
) -> frozenset[str]:
    """Return builtin skills whose connection is connected."""
    return frozenset(
        skill.slug for skill in manifest.skills if skill.connection in connected
    )


def inactive_skill_slugs(
    manifest: ContentPackManifest, connected: frozenset[str]
) -> frozenset[str]:
    """Return builtin skills to hide from every agent."""
    return frozenset(
        skill.slug for skill in manifest.skills if skill.connection not in connected
    )


def evaluate_agent(
    manifest: ContentPackManifest,
    agent: ContentPackAgent,
    active_skills: Iterable[str],
    *,
    model_ready: bool,
    installed: bool = True,
) -> AgentStatusRead:
    """Compute a builtin agent's availability from its slots.

    Ready when the agent preset exists in the workspace, every required slot
    has at least one active skill, and the default model is usable. Optional
    slots only add abilities.
    """
    active = set(active_skills)
    category_names = {category.id: category.name for category in manifest.categories}
    connection_names = {c.id: c.name for c in manifest.connections}
    slots: list[AgentSlotRead] = []
    missing: list[str] = []
    for slot in agent.slots:
        in_category = [s for s in manifest.skills if s.category == slot.category]
        filled = [s.slug for s in in_category if s.slug in active]
        slots.append(
            AgentSlotRead(
                category=slot.category,
                category_name=category_names.get(slot.category, slot.category),
                required=slot.required,
                active_skills=filled,
                connections=[connection_names[s.connection] for s in in_category],
            )
        )
        if slot.required and not filled:
            missing.append(slot.category)
    return AgentStatusRead(
        slug=agent.slug,
        name=agent.name,
        description=agent.description,
        starter_prompt=agent.starter_prompt,
        installed=installed,
        ready=installed and not missing and model_ready,
        slots=slots,
        missing_slots=missing,
        needs_model=not model_ready,
    )


def evaluate_content_pack(
    manifest: ContentPackManifest,
    facts: ConnectionFacts,
    *,
    model: ModelStatusRead,
    install: InstallStatusRead,
    agent_bound_skills: Mapping[str, frozenset[str]] | None = None,
    workflow_schedules: Mapping[str, Sequence[WorkflowScheduleStatusRead]]
    | None = None,
) -> ContentPackRead:
    """Compute every status in the content pack for one workspace."""
    connections = [evaluate_connection(c, facts) for c in manifest.connections]
    connected = frozenset(
        c.id for c in connections if c.status == ConnectionStatus.CONNECTED
    )
    response_action_specs = {
        str(response_action.ref): load_response_action_spec(response_action)
        for response_action in manifest.response_actions
    }
    workflow_requires = {
        workflow.alias: set(workflow.requires) for workflow in manifest.workflows
    }
    response_action_requires: dict[str, list[str]] = {}
    for response_action in manifest.response_actions:
        spec = response_action_specs[str(response_action.ref)]
        requires = workflow_requires.get(spec.workflow_alias or "", set()).copy()
        if spec.revert is not None and spec.revert.workflow_alias is not None:
            requires.update(workflow_requires.get(spec.revert.workflow_alias, set()))
        response_action_requires[str(response_action.ref)] = sorted(requires)
    for connection in connections:
        connection.unlocks_skills = [
            s.slug for s in manifest.skills if s.connection == connection.id
        ]
        connection.unlocks_workflows = [
            w.alias for w in manifest.workflows if connection.id in w.requires
        ]
        connection.unlocks_response_actions = [
            ref
            for ref, requires in response_action_requires.items()
            if connection.id in requires
        ]
    active = active_skill_slugs(manifest, connected)
    installed_skills = set(install.skill_ids)

    def _effective_agent_skills(agent_slug: str) -> frozenset[str]:
        if agent_slug not in install.agent_ids:
            return active
        if agent_bound_skills is not None:
            return active & agent_bound_skills.get(agent_slug, frozenset())
        return active & installed_skills

    schedules_by_alias = workflow_schedules or {}
    workflows: list[WorkflowStatusRead] = []
    for workflow in manifest.workflows:
        wf_installed = workflow.alias in install.workflow_ids
        wf_active = all(c in connected for c in workflow.requires)
        wf_schedules = list(schedules_by_alias.get(workflow.alias, ()))
        workflows.append(
            WorkflowStatusRead(
                alias=workflow.alias,
                title=workflow.title,
                description=workflow.description,
                installed=wf_installed,
                active=wf_active,
                ready=wf_installed and wf_active,
                requires=list(workflow.requires),
                missing_connections=[
                    c for c in workflow.requires if c not in connected
                ],
                writes_tables=list(workflow.writes_tables),
                schedules=wf_schedules,
                online=any(s.status == "online" for s in wf_schedules),
            )
        )
    active_workflows = {w.alias for w in workflows if w.active}
    response_actions = []
    for response_action in manifest.response_actions:
        spec = response_action_specs[str(response_action.ref)]
        workflow_alias = spec.workflow_alias
        if workflow_alias is None:
            continue
        requires = response_action_requires[str(response_action.ref)]
        installed = response_action.ref in install.response_action_ids
        response_action_active = all(connection in connected for connection in requires)
        response_actions.append(
            ResponseActionStatusRead(
                ref=str(response_action.ref),
                title=spec.title,
                description=spec.description,
                workflow_alias=workflow_alias,
                revert_workflow_alias=(
                    spec.revert.workflow_alias if spec.revert is not None else None
                ),
                classification=spec.classification,
                installed=installed,
                active=response_action_active,
                ready=installed and response_action_active,
                requires=requires,
                missing_connections=[
                    connection for connection in requires if connection not in connected
                ],
            )
        )
    return ContentPackRead(
        version=manifest.version,
        categories=[CategoryRead(id=c.id, name=c.name) for c in manifest.categories],
        connections=connections,
        skills=[
            SkillStatusRead(
                slug=skill.slug,
                title=skill.title,
                description=skill_description(skill),
                category=skill.category,
                connection=skill.connection,
                tools=skill_tools(skill),
                active=skill.slug in active,
            )
            for skill in manifest.skills
        ],
        agents=[
            evaluate_agent(
                manifest,
                agent,
                _effective_agent_skills(agent.slug),
                model_ready=model.ready,
                installed=agent.slug in install.agent_ids,
            )
            for agent in manifest.agents
        ],
        workflows=workflows,
        response_actions=response_actions,
        tables=[
            TableStatusRead(
                name=table.name,
                description=table.description,
                columns=[column.name for column in table.columns],
                filled_by=[
                    w.alias
                    for w in manifest.workflows
                    if table.name in w.writes_tables and w.alias in active_workflows
                ],
            )
            for table in manifest.tables
        ],
        model=model,
        install=install,
    )


def builtin_agent(manifest: ContentPackManifest, slug: str) -> ContentPackAgent | None:
    return next((agent for agent in manifest.agents if agent.slug == slug), None)


def builtin_workflow(
    manifest: ContentPackManifest, alias: str
) -> ContentPackWorkflow | None:
    return next(
        (workflow for workflow in manifest.workflows if workflow.alias == alias), None
    )


def builtin_skill_slugs(manifest: ContentPackManifest) -> frozenset[str]:
    return frozenset(skill.slug for skill in manifest.skills)


def missing_slot_connections(status: AgentStatusRead) -> Mapping[str, list[str]]:
    """Map each missing required slot to the connections that would fill it."""
    by_category = {slot.category: slot.connections for slot in status.slots}
    return {
        category: by_category.get(category, []) for category in status.missing_slots
    }
