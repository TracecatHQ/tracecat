import type {
  AgentStatusRead,
  ConnectionRead,
  ContentPackRead,
  SkillStatusRead,
  SyncResourceType,
  WorkflowScheduleStatusRead,
  WorkflowStatusRead,
  WorkspaceAgentModelRead,
} from "@/client"
import { workflowUuidToShortId } from "@/lib/workflow-ids"

const VENDOR_INITIALS: Record<string, string> = {
  crowdstrike: "CS",
  sentinel_one: "S1",
  elastic_security: "EL",
  datadog: "DD",
}

/** Format a count with singular/plural noun (e.g. "1 skill", "7 skills"). */
export function pluralize(
  count: number,
  singular: string,
  plural = `${singular}s`
): string {
  return `${count} ${count === 1 ? singular : plural}`
}

/** Build a workspace chat URL for trying an installed agent preset. */
export function tryAgentHref(
  workspaceId: string,
  agentId: string,
  starterPrompt?: string
): string {
  const params = new URLSearchParams({ preset: agentId })
  if (starterPrompt?.trim()) {
    params.set("prompt", starterPrompt.trim())
  }
  return `/workspaces/${workspaceId}/chat?${params.toString()}`
}

/** Derive the two-letter initials badge for a vendor connection. */
export function vendorInitials(connection: ConnectionRead): string {
  const fixed = VENDOR_INITIALS[connection.id]
  if (fixed) return fixed
  const words = connection.name.split(/\s+/).filter(Boolean)
  if (words.length > 1) {
    return (words[0][0] + words[1][0]).toUpperCase()
  }
  return connection.name.slice(0, 2).toUpperCase()
}

/** "API token + URL", "OAuth or API token + URL", ... */
export function authLabel(connection: ConnectionRead): string {
  const methods = connection.auth.map((auth) =>
    auth.kind === "oauth" ? "OAuth" : auth.name
  )
  const required = (connection.settings ?? []).filter((s) => s.required)
  let suffix = ""
  if (required.length > 0) {
    suffix = required.every((s) => /url|domain/i.test(`${s.key} ${s.name}`))
      ? " + URL"
      : " + settings"
  }
  return methods.join(" or ") + suffix
}

/** Look up the display name for a content-pack category ID. */
export function categoryName(
  pack: ContentPackRead,
  categoryId: string
): string {
  return pack.categories.find((c) => c.id === categoryId)?.name ?? categoryId
}

function connectionByName(
  pack: ContentPackRead,
  name: string
): ConnectionRead | undefined {
  return pack.connections.find((c) => c.name === name)
}

/** Look up a connection by its manifest identifier. */
export function connectionById(
  pack: ContentPackRead,
  id: string
): ConnectionRead | undefined {
  return pack.connections.find((c) => c.id === id)
}

/** Connections that would fill an agent's empty required slots. */
export function agentMissingConnections(
  pack: ContentPackRead,
  agent: AgentStatusRead
): ConnectionRead[] {
  const missing = new Set(agent.missing_slots ?? [])
  return agent.slots
    .filter((slot) => missing.has(slot.category))
    .flatMap((slot) =>
      slot.connections
        .map((name) => connectionByName(pack, name))
        .filter((c): c is ConnectionRead => c !== undefined)
    )
}

/** Skill, agent, or workflow that connecting a vendor can turn on. */
export type TurnsOnItem =
  | { kind: "skill"; skill: SkillStatusRead }
  | { kind: "agent"; agent: AgentStatusRead }
  | { kind: "workflow"; workflow: WorkflowStatusRead }

/** Inactive resources that connecting this tool can turn on. */
export function turnsOn(
  pack: ContentPackRead,
  connection: ConnectionRead
): TurnsOnItem[] {
  const skills: TurnsOnItem[] = pack.skills
    .filter((skill) => skill.connection === connection.id && !skill.active)
    .map((skill) => ({ kind: "skill", skill }))
  const agents: TurnsOnItem[] = pack.agents
    .filter((agent) => agent.installed && !agent.ready)
    .filter((agent) =>
      agent.slots.some(
        (slot) =>
          slot.category === connection.category &&
          slot.connections.includes(connection.name)
      )
    )
    .map((agent) => ({ kind: "agent", agent }))
  const workflows: TurnsOnItem[] = pack.workflows
    .filter(
      (workflow) =>
        (workflow.requires ?? []).includes(connection.id) && !workflow.ready
    )
    .map((workflow) => ({ kind: "workflow", workflow }))
  return [...skills, ...agents, ...workflows]
}

/** Built-in workflows whose schedules are online and that depend on ``connectionId``. */
export function affectedOnlineWorkflows(
  pack: ContentPackRead | undefined,
  connectionId: string
): WorkflowStatusRead[] {
  if (!pack) return []
  return pack.workflows.filter(
    (workflow) =>
      workflow.online === true &&
      (workflow.requires ?? []).includes(connectionId)
  )
}

/** Online built-in workflows that use ``secretName`` in the default environment. */
export function affectedOnlineWorkflowsForSecret(
  pack: ContentPackRead | undefined,
  secretName: string,
  environment: string
): WorkflowStatusRead[] {
  if (!pack || environment !== "default") return []
  const affected = new Map<string, WorkflowStatusRead>()
  for (const connection of pack.connections) {
    const usesSecret = connection.auth.some(
      (auth) => auth.kind === "secret" && auth.secret === secretName
    )
    if (!usesSecret) continue
    // If another auth alternative (e.g. OAuth) is independently satisfied,
    // deleting this secret does not disconnect the vendor.
    const hasOtherSatisfiedAuth = connection.auth.some(
      (auth) =>
        auth.satisfied &&
        !(auth.kind === "secret" && auth.secret === secretName)
    )
    if (hasOtherSatisfiedAuth) continue
    for (const workflow of affectedOnlineWorkflows(pack, connection.id)) {
      affected.set(workflow.alias, workflow)
    }
  }
  return Array.from(affected.values())
}

/** Online built-in workflows that use the OAuth provider ``providerId``. */
export function affectedOnlineWorkflowsForOAuthProvider(
  pack: ContentPackRead | undefined,
  providerId: string
): WorkflowStatusRead[] {
  if (!pack) return []
  const affected = new Map<string, WorkflowStatusRead>()
  for (const connection of pack.connections) {
    const usesProvider = connection.auth.some(
      (auth) => auth.kind === "oauth" && auth.provider_id === providerId
    )
    if (!usesProvider) continue
    const hasOtherSatisfiedAuth = connection.auth.some(
      (auth) =>
        auth.satisfied &&
        !(auth.kind === "oauth" && auth.provider_id === providerId)
    )
    if (hasOtherSatisfiedAuth) continue
    for (const workflow of affectedOnlineWorkflows(pack, connection.id)) {
      affected.set(workflow.alias, workflow)
    }
  }
  return Array.from(affected.values())
}

/** Format a workflow schedule cadence for compact UI badges. */
export function formatScheduleCadence(
  schedule: WorkflowScheduleStatusRead
): string {
  if (schedule.cron) return schedule.cron
  const seconds = schedule.every_seconds
  if (seconds == null) return "Scheduled"
  if (seconds === 3600) return "Every hour"
  if (seconds === 86400) return "Every day"
  if (seconds % 3600 === 0) return `Every ${seconds / 3600}h`
  if (seconds % 60 === 0) return `Every ${seconds / 60}m`
  return `Every ${seconds}s`
}

const PREFERRED_DEFAULT_MODELS: Record<string, string[]> = {
  openai: ["gpt-5.4", "gpt-5", "gpt-4o"],
  anthropic: [
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-4-sonnet-20250514",
  ],
  gemini: ["gemini-2.5-pro", "gemini-2.5-flash"],
  mistral: ["mistral-large-latest", "mistral-medium-latest"],
}

/**
 * Pick a sensible default model from newly enabled workspace models for a
 * provider when the organization does not have a default model yet.
 */
export function pickPreferredDefaultModel(
  models: WorkspaceAgentModelRead[],
  provider: string
): WorkspaceAgentModelRead | undefined {
  const candidates = models.filter((m) => m.model_provider === provider)
  if (candidates.length === 0) return undefined

  const current = candidates.filter((m) => m.lifecycle === null)
  const pool = current.length > 0 ? current : candidates
  for (const preferredName of PREFERRED_DEFAULT_MODELS[provider] ?? []) {
    const match = pool.find((m) => m.model_name === preferredName)
    if (match) return match
  }
  return pool[0]
}

/** Summarize active/inactive skills, ready/not-ready agents and workflows, and connected vendors. */
export function contentPackCounts(pack: ContentPackRead) {
  const skillsActive = pack.skills.filter((s) => s.active).length
  const agentsReady = pack.agents.filter((a) => a.ready).length
  const workflowsReady = pack.workflows.filter((w) => w.ready === true).length
  const connected = pack.connections.filter(
    (c) => c.status === "connected"
  ).length
  return {
    skillsActive,
    skillsInactive: pack.skills.length - skillsActive,
    agentsReady,
    agentsNotReady: pack.agents.length - agentsReady,
    workflowsReady,
    workflowsNotReady: pack.workflows.length - workflowsReady,
    connected,
  }
}

/** What a built-in connection backed by one secret still needs. */
export type BuiltinSecretGap = {
  connectionId: string
  connectionName: string
  /** Short status for the Credentials page, e.g. "Needs URL". */
  label: string
}

/**
 * Find the built-in connection a secret backs when Getting started still
 * reports it incomplete, so the Credentials page does not say "Connected".
 */
export function builtinSecretGap(
  pack: ContentPackRead | undefined,
  secretName: string
): BuiltinSecretGap | null {
  for (const connection of pack?.connections ?? []) {
    if (connection.status !== "incomplete") continue
    const auth = connection.auth.find(
      (a) => a.kind === "secret" && a.secret === secretName
    )
    if (!auth) continue
    const missingKeys = auth.missing_keys ?? []
    const missingSettings = (connection.settings ?? []).filter(
      (s) => s.required && !s.is_set
    )
    let label = "Incomplete"
    if (!auth.satisfied && missingKeys.length > 0) {
      label = `Needs ${missingKeys.join(", ")}`
    } else if (missingSettings.some((s) => s.key === "base_url")) {
      label = "Needs URL"
    } else if (missingSettings.length > 0) {
      label = `Needs ${missingSettings.map((s) => s.name).join(", ")}`
    }
    return {
      connectionId: connection.id,
      connectionName: connection.name,
      label,
    }
  }
  return null
}

/** The connection a not-ready built-in resource should connect next. */
export type BuiltinConnectTarget = {
  connectionId: string
  connectionName: string
  /** Button text, e.g. "Connect" or "Connect SIEM". */
  label: string
}

/** Readiness of one built-in resource, as the Library page shows it. */
export type BuiltinReadiness = {
  on: boolean
  /** "Active"/"Inactive" for skills, "Ready"/"Not ready" for agents and workflows. */
  label: string
  /** Hint shown next to the pill; already omits what the connect action says. */
  reason: string | null
  connect: BuiltinConnectTarget | null
  /** Workflow schedule pill text when the workflow is ready, else null. */
  schedule: string | null
}

/** Readiness of a built-in skill. */
export function skillReadiness(
  pack: ContentPackRead,
  skill: SkillStatusRead,
  canConnect: boolean
): BuiltinReadiness {
  const connection = connectionById(pack, skill.connection)
  const connect =
    !skill.active && connection && canConnect
      ? {
          connectionId: connection.id,
          connectionName: connection.name,
          label: "Connect",
        }
      : null
  let reason: string | null = null
  if (!skill.active && connection && !connect) {
    reason = `Connect ${connection.name}`
  }
  return {
    on: skill.active,
    label: skill.active ? "Active" : "Inactive",
    reason,
    connect,
    schedule: null,
  }
}

function formatCategoryTarget(categoryName: string): string {
  if (categoryName === "SIEM") return "a SIEM"
  if (categoryName === "EDR") return "an EDR"
  return categoryName
}

/** Readiness of a built-in agent; the connect label names the missing slot. */
export function agentReadiness(
  pack: ContentPackRead,
  agent: AgentStatusRead,
  canConnect: boolean
): BuiltinReadiness {
  const missing = agentMissingConnections(pack, agent)
  const missingSlotNames = agent.slots
    .filter((slot) => (agent.missing_slots ?? []).includes(slot.category))
    .map((slot) => slot.category_name)
  const connect =
    !agent.ready && missing.length > 0 && canConnect
      ? {
          connectionId: missing[0].id,
          connectionName: missing[0].name,
          label: `Connect ${missingSlotNames[0] ?? missing[0].name}`,
        }
      : null
  const parts: string[] = []
  if (!agent.ready && !agent.installed) {
    parts.push("Not installed")
  } else if (!agent.ready) {
    if (agent.needs_model) parts.push("Needs a model")
    // The connect action names the first missing slot itself.
    if (missingSlotNames.length > 0 && !connect) {
      const targets = missingSlotNames.map(formatCategoryTarget).join(" and ")
      parts.push(`Connect ${targets}`)
    }
  }
  return {
    on: agent.ready,
    label: agent.ready ? "Ready" : "Not ready",
    reason: parts.length > 0 ? parts.join(" · ") : null,
    connect,
    schedule: null,
  }
}

/** The schedule a workflow's pause/enable control acts on: the running one first. */
export function workflowPrimarySchedule(
  workflow: WorkflowStatusRead
): WorkflowScheduleStatusRead | undefined {
  if (workflow.online === true) {
    const running = workflow.schedules?.find((s) => s.status === "online")
    if (running) return running
  }
  return workflow.schedules?.[0]
}

/** Readiness of a built-in workflow, including its schedule state when ready. */
export function workflowReadiness(
  pack: ContentPackRead,
  workflow: WorkflowStatusRead,
  canConnect: boolean
): BuiltinReadiness {
  const isReady = workflow.ready === true
  const missing = (workflow.missing_connections ?? [])
    .map((id) => connectionById(pack, id))
    .filter((c): c is ConnectionRead => c !== undefined)
  const connect =
    !isReady && missing.length > 0 && canConnect
      ? {
          connectionId: missing[0].id,
          connectionName: missing[0].name,
          label: "Connect",
        }
      : null
  let reason: string | null = null
  if (!isReady && workflow.installed === false) {
    reason = "Not installed"
  } else if (!isReady && !connect) {
    const names = (workflow.missing_connections ?? []).map(
      (id) => connectionById(pack, id)?.name ?? id
    )
    if (names.length > 0) reason = `Connect ${names.join(" and ")}`
  }
  const primary = workflowPrimarySchedule(workflow)
  let schedule: string | null = null
  if (isReady && primary) {
    schedule =
      workflow.online === true
        ? formatScheduleCadence(primary)
        : "Schedule offline"
  }
  return {
    on: isReady,
    label: isReady ? "Ready" : "Not ready",
    reason,
    connect,
    schedule,
  }
}

/** Resource types the per-type pages show built-in readiness for. */
export type BuiltinReadinessType = Extract<
  SyncResourceType,
  "skill" | "agent_preset" | "workflow"
>

function slugForLocalId(
  ids: { [key: string]: string } | null | undefined,
  localId: string,
  normalize: (id: string) => string = (id) => id
): string | undefined {
  const target = normalize(localId)
  return Object.entries(ids ?? {}).find(
    ([, id]) => normalize(id) === target
  )?.[0]
}

/**
 * Readiness of the built-in resource with this local id, or null for
 * resources the content pack did not install (including detached copies).
 */
export function builtinReadinessFor(
  pack: ContentPackRead | undefined,
  resourceType: BuiltinReadinessType,
  localId: string,
  canConnect: boolean
): BuiltinReadiness | null {
  if (!pack) return null
  switch (resourceType) {
    case "skill": {
      const slug = slugForLocalId(pack.install.skill_ids, localId)
      const skill = pack.skills.find((s) => s.slug === slug)
      return skill ? skillReadiness(pack, skill, canConnect) : null
    }
    case "agent_preset": {
      const slug = slugForLocalId(pack.install.agent_ids, localId)
      const agent = pack.agents.find((a) => a.slug === slug)
      return agent ? agentReadiness(pack, agent, canConnect) : null
    }
    case "workflow": {
      // Workflow pages use short `wf_` ids; the install map holds UUIDs.
      const alias = slugForLocalId(
        pack.install.workflow_ids,
        localId,
        workflowUuidToShortId
      )
      const workflow = pack.workflows?.find((w) => w.alias === alias)
      return workflow ? workflowReadiness(pack, workflow, canConnect) : null
    }
  }
}
