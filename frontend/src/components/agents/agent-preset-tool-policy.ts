import { type UseFormReturn, useWatch } from "react-hook-form"
import type {
  AgentPresetRead,
  AgentPresetToolPolicyPreview,
  AgentPresetToolPolicyRead,
  ResourceBinding,
} from "@/client"
import type { AgentPresetFormValues } from "@/components/agents/agent-presets-builder"
import { useAgentPresetToolPolicyPreview } from "@/hooks/use-agent-presets"

function sorted(values: string[]): string[] {
  return [...new Set(values.filter(Boolean))].sort()
}

/** Preview request with every list sorted, so equal drafts serialize equally. */
function toolPolicyRequest({
  skillIds,
  namespaces,
  mcpIntegrations,
  resourceBindings,
}: {
  skillIds: string[]
  namespaces: string[]
  mcpIntegrations: string[]
  resourceBindings: ResourceBinding[]
}): AgentPresetToolPolicyPreview {
  return {
    actions: [],
    namespaces: sorted(namespaces),
    mcp_integrations: sorted(mcpIntegrations),
    skill_ids: sorted(skillIds),
    tool_approvals: {},
    resource_bindings: resourceBindings
      .map(({ kind, resource_id, access }) => ({ kind, resource_id, access }))
      .sort((a, b) =>
        `${a.kind}:${a.resource_id}`.localeCompare(`${b.kind}:${b.resource_id}`)
      ),
  }
}

/**
 * Tool limit, skill-provided tools and resource tool count for the current
 * draft: the saved policy while the draft's request matches the saved one, a
 * server preview otherwise.
 */
export function useLiveToolPolicy({
  workspaceId,
  form,
  preset,
}: {
  workspaceId: string
  form: UseFormReturn<AgentPresetFormValues>
  preset?: AgentPresetRead | null
}): {
  skillActions?: string[] | null
  maxTools?: number | null
  resourceToolCount: number
} {
  const skills = useWatch({ control: form.control, name: "skills" })
  const resourceBindings = useWatch({
    control: form.control,
    name: "resourceBindings",
  })
  const namespaces = useWatch({ control: form.control, name: "namespaces" })
  const mcpIntegrations = useWatch({
    control: form.control,
    name: "mcpIntegrations",
  })
  const request = toolPolicyRequest({
    skillIds: skills.map((skill) => skill.skillId),
    namespaces: namespaces ?? [],
    mcpIntegrations: mcpIntegrations ?? [],
    resourceBindings: (resourceBindings ?? []).map((binding) => ({
      kind: binding.kind,
      resource_id: binding.resourceId,
      access: binding.access,
    })),
  })
  const saved = preset?.tool_policy
  const isSaved =
    preset != null &&
    saved != null &&
    JSON.stringify(request) ===
      JSON.stringify(
        toolPolicyRequest({
          skillIds: (preset.skills ?? []).map((skill) => skill.skill_id),
          namespaces: preset.namespaces ?? [],
          mcpIntegrations: preset.mcp_integrations ?? [],
          resourceBindings: preset.resource_bindings ?? [],
        })
      )
  const { data: preview } = useAgentPresetToolPolicyPreview(
    workspaceId,
    request,
    { enabled: !isSaved }
  )
  const policy: AgentPresetToolPolicyRead | undefined = isSaved
    ? saved
    : preview
  return {
    skillActions: policy?.skill_actions,
    maxTools: policy?.max_tools ?? saved?.max_tools,
    resourceToolCount:
      policy?.resource_tool_count ?? saved?.resource_tool_count ?? 0,
  }
}

/** Label and detail of the configured output type. */
export function describeOutput(
  kind: AgentPresetFormValues["outputTypeKind"],
  dataType: string | undefined,
  json: string | undefined
): { label: string; meta: string; invalid: boolean } {
  if (kind === "data-type") {
    return { label: "Structured", meta: dataType ?? "", invalid: false }
  }
  if (kind !== "json") {
    return { label: "Text", meta: "", invalid: false }
  }
  try {
    const parsed = JSON.parse(json ?? "")
    const properties =
      parsed && typeof parsed === "object" && !Array.isArray(parsed)
        ? parsed.properties
        : undefined
    if (!properties || typeof properties !== "object") {
      return { label: "JSON schema", meta: "", invalid: false }
    }
    const count = Object.keys(properties).length
    return {
      label: "JSON schema",
      meta: `${count} ${count === 1 ? "field" : "fields"}`,
      invalid: false,
    }
  } catch {
    return { label: "JSON schema", meta: "invalid", invalid: true }
  }
}
