import {
  $ReasoningLevel,
  type AgentPresetCreate,
  type AgentPresetRead,
  type AgentPresetUpdate,
  type ReasoningLevel,
} from "@/client"
import type { EnabledModelOption } from "@/components/agents/agent-model-combobox"
import { getApiErrorDetail } from "@/lib/errors"
import { slugify } from "@/lib/utils"

export type AgentPresetFormMode = "create" | "edit"

/** Return a readable preset error, including the effective tool limit. */
export function getAgentPresetErrorMessage(
  error: unknown,
  fallback: string
): string {
  if (
    typeof error === "object" &&
    error !== null &&
    "body" in error &&
    typeof error.body === "object" &&
    error.body !== null &&
    "detail" in error.body
  ) {
    const detail = error.body.detail
    if (
      typeof detail === "object" &&
      detail !== null &&
      "code" in detail &&
      detail.code === "agent_tool_limit_exceeded" &&
      "tool_count" in detail &&
      typeof detail.tool_count === "number" &&
      "max_tools" in detail &&
      typeof detail.max_tools === "number"
    ) {
      return `This agent has ${detail.tool_count} tools; the limit is ${detail.max_tools}.`
    }
  }
  return getApiErrorDetail(error) ?? fallback
}

/**
 * Backend preset fields whose change makes the API cut a new preset version.
 * Mirrors `AgentPresetService.EXECUTION_FIELDS` in
 * `tracecat/agent/preset/service.py`. Keep both sides in sync.
 */
export const AGENT_PRESET_PUBLISHING_FIELDS: ReadonlySet<string> = new Set([
  "instructions",
  "inherit_default_model",
  "model_name",
  "model_provider",
  "catalog_id",
  "base_url",
  "output_type",
  "actions",
  "namespaces",
  "tool_approvals",
  "tool_tunnels",
  "mcp_integrations",
  "agents",
  "retries",
  "reasoning_effort",
  "enable_internet_access",
])

/**
 * Whether the agent builder offers "Workspace default" as a model choice.
 *
 * Default-model inheritance requires the built-in content pack. When the pack
 * is unavailable, the option stays visible only for a preset that already
 * inherits so it can still be shown and saved as it is.
 */
export function canOfferWorkspaceDefaultModel({
  builtinContentPackEnabled,
  savedInheritsDefaultModel,
}: {
  builtinContentPackEnabled: boolean
  savedInheritsDefaultModel: boolean
}): boolean {
  return builtinContentPackEnabled || savedInheritsDefaultModel
}

/**
 * Whether an inherited workspace default is ready for preset chat creation.
 */
export function isInheritedDefaultModelReady({
  enabledModelsLoaded,
  enabledModelsError,
  defaultModelOption,
}: {
  enabledModelsLoaded: boolean
  enabledModelsError?: unknown
  defaultModelOption: EnabledModelOption | null
}): boolean {
  return (
    enabledModelsLoaded && !enabledModelsError && defaultModelOption !== null
  )
}

export function buildSkillCommandItemValue({
  id,
  name,
  description,
}: {
  id: string
  name: string
  description?: string | null
}): string {
  const safeDescription = buildCommandSearchSegment(description ?? "")
  return ["skill", id, name, safeDescription].filter(Boolean).join(":")
}

function buildCommandSearchSegment(value: string): string {
  return value
    .normalize("NFKC")
    .toLowerCase()
    .trim()
    .replace(/[^\p{L}\p{N}\s-]/gu, "")
    .replace(/[-\s]+/g, "-")
    .replace(/^-+|-+$/g, "")
}

export function getDuplicateItemName(name: string, fallback: string): string {
  const trimmedName = name.trim()
  return `Copy of ${trimmedName || fallback}`
}

export function buildDuplicateAgentSlug(
  slug: string,
  existingSlugs: Iterable<string>
): string {
  const normalizedSourceSlug = slugify(slug.trim(), "-") || "agent"
  const baseSlug =
    slugify(`copy-of-${normalizedSourceSlug}`, "-") || "copy-of-agent"
  const slugSet = new Set(existingSlugs)

  if (!slugSet.has(baseSlug)) {
    return baseSlug
  }

  let suffix = 2
  while (slugSet.has(`${baseSlug}-${suffix}`)) {
    suffix += 1
  }
  return `${baseSlug}-${suffix}`
}

export function buildDuplicateAgentPresetPayload(
  preset: AgentPresetRead,
  existingSlugs: Iterable<string>
): AgentPresetCreate {
  const inheritDefaultModel = Boolean(preset.inherit_default_model)
  return {
    name: getDuplicateItemName(preset.name, "agent"),
    slug: buildDuplicateAgentSlug(preset.slug || preset.name, existingSlugs),
    description: preset.description ?? null,
    instructions: preset.instructions ?? null,
    inherit_default_model: inheritDefaultModel,
    model_name: inheritDefaultModel ? null : (preset.model_name ?? null),
    model_provider: inheritDefaultModel
      ? null
      : (preset.model_provider ?? null),
    catalog_id: inheritDefaultModel ? null : (preset.catalog_id ?? null),
    base_url: inheritDefaultModel ? null : (preset.base_url ?? null),
    output_type: preset.output_type ?? null,
    actions: preset.actions ?? null,
    namespaces: preset.namespaces ?? null,
    tool_approvals: preset.tool_approvals ?? null,
    tool_tunnels: preset.tool_tunnels ?? null,
    mcp_integrations: preset.mcp_integrations ?? null,
    agents: preset.agents,
    retries: preset.retries,
    reasoning_effort: preset.reasoning_effort,
    enable_internet_access: preset.enable_internet_access,
  }
}

export function buildAgentPresetUpdatePayload(
  payload: AgentPresetCreate,
  { skillsChanged }: { skillsChanged: boolean }
): AgentPresetUpdate {
  const updatePayload: AgentPresetUpdate = { ...payload }
  if (!skillsChanged) {
    delete updatePayload.skills
  }
  return updatePayload
}

export function canSubmitAgentPresetForm({
  mode,
  isDirty,
  name,
  modelProvider,
  modelName,
  inheritDefaultModel = false,
}: {
  mode: AgentPresetFormMode
  isDirty: boolean
  name: string
  modelProvider: string
  modelName: string
  inheritDefaultModel?: boolean
}) {
  const hasRequiredFields =
    name.trim().length > 0 &&
    (inheritDefaultModel ||
      (modelProvider.trim().length > 0 && modelName.trim().length > 0))

  if (mode === "edit") {
    return isDirty && hasRequiredFields
  }

  return hasRequiredFields
}

/** Reasoning efforts in order, from none to most. */
export const REASONING_LEVELS = $ReasoningLevel.enum

export const REASONING_LEVEL_LABELS: Record<ReasoningLevel, string> = {
  off: "Off",
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra high",
  max: "Max",
}

export const DEFAULT_REASONING_EFFORT: ReasoningLevel = "medium"

/**
 * Effective level when a preset has no explicit reasoning_effort set:
 * medium, rounded to the nearest lower (else lowest) supported non-off level,
 * or off for off-only / non-reasoning models.
 */
export function effectiveDefaultReasoningLevel(
  modelLevels: readonly ReasoningLevel[] | null
): ReasoningLevel {
  if (modelLevels === null) return DEFAULT_REASONING_EFFORT
  if (modelLevels.length > 0 && modelLevels.every((level) => level === "off")) {
    return "off"
  }
  if (modelLevels.includes(DEFAULT_REASONING_EFFORT)) {
    return DEFAULT_REASONING_EFFORT
  }
  const nonOff = REASONING_LEVELS.filter(
    (level) => level !== "off" && modelLevels.includes(level)
  )
  const candidates =
    nonOff.length > 0
      ? nonOff
      : REASONING_LEVELS.filter((level) => modelLevels.includes(level))
  if (candidates.length === 0) return DEFAULT_REASONING_EFFORT
  const targetRank = REASONING_LEVELS.indexOf(DEFAULT_REASONING_EFFORT)
  const lower = candidates.filter(
    (level) => REASONING_LEVELS.indexOf(level) < targetRank
  )
  return lower.length > 0 ? lower[lower.length - 1] : candidates[0]
}

/** Narrow a string to a ReasoningLevel, or null if it is not a valid level. */
export function parseReasoningLevel(value: string): ReasoningLevel | null {
  return REASONING_LEVELS.find((level) => level === value) ?? null
}

/** Return the reasoning levels supported by the preset's active model (inherited default or explicit). */
export function getActiveReasoningLevels({
  inheritDefaultModel,
  defaultModelOption,
  selectedModel,
}: {
  inheritDefaultModel: boolean
  defaultModelOption: Pick<EnabledModelOption, "reasoningLevels"> | null
  selectedModel: Pick<EnabledModelOption, "reasoningLevels"> | null
}): ReasoningLevel[] | null {
  if (inheritDefaultModel) {
    return defaultModelOption?.reasoningLevels ?? null
  }
  return selectedModel?.reasoningLevels ?? null
}

/**
 * Levels the editor offers: the model's own when known, plus the saved level
 * so it stays visible. Runs round an unsupported level down.
 */
export function selectableReasoningLevels(
  modelLevels: readonly ReasoningLevel[] | null,
  current: ReasoningLevel | null
): ReasoningLevel[] {
  if (modelLevels === null) return [...REASONING_LEVELS]
  return REASONING_LEVELS.filter(
    (level) => level === current || modelLevels.includes(level)
  )
}
