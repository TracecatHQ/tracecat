import {
  type AgentProviderKeyBindingRead,
  type AgentProviderKeyRead,
  createAgentProviderKeyBinding,
  deleteAgentProviderKeyBinding,
  replaceAgentProviderKeyBindingKey,
} from "@/client"

/** A workspace, or one agent preset in it, that can hold a provider key. */
export interface KeyTarget {
  workspaceId: string
  presetId: string | null
}

/** Return a stable identity for a binding target. */
export function keyTargetId(target: KeyTarget): string {
  return `${target.workspaceId}/${target.presetId ?? ""}`
}

/** Return the target's binding for the provider, if any. */
export function findBinding(
  bindings: readonly AgentProviderKeyBindingRead[],
  target: KeyTarget,
  provider: string
): AgentProviderKeyBindingRead | undefined {
  return bindings.find(
    (binding) =>
      binding.provider === provider &&
      binding.workspace_id === target.workspaceId &&
      (binding.preset_id ?? null) === target.presetId
  )
}

/**
 * Give a target the key for a provider, or none, with one write: create a
 * binding, swap its key, or delete it.
 */
export async function setTargetKey(
  bindings: readonly AgentProviderKeyBindingRead[],
  target: KeyTarget,
  provider: string,
  keyId: string | null
): Promise<void> {
  const binding = findBinding(bindings, target, provider)
  if (binding?.key_id === keyId) {
    return
  }
  if (!binding) {
    if (keyId) {
      await createAgentProviderKeyBinding({
        requestBody: {
          key_id: keyId,
          workspace_id: target.workspaceId,
          preset_id: target.presetId,
        },
      })
    }
    return
  }
  if (keyId) {
    await replaceAgentProviderKeyBindingKey({
      bindingId: binding.id,
      requestBody: { key_id: keyId },
    })
    return
  }
  await deleteAgentProviderKeyBinding({ bindingId: binding.id })
}

/** Names the assignment views show for workspaces and presets. */
export interface TargetNames {
  workspaces: ReadonlyMap<string, string>
  presets: ReadonlyMap<string, string>
}

/** Return the display name of a binding's workspace or preset. */
export function targetName(
  binding: Pick<AgentProviderKeyBindingRead, "workspace_id" | "preset_id">,
  names: TargetNames
): string {
  if (binding.preset_id) {
    return names.presets.get(binding.preset_id) ?? "Unknown preset"
  }
  return names.workspaces.get(binding.workspace_id) ?? "Unknown workspace"
}

const plural = (count: number, word: string) =>
  `${count} ${word}${count === 1 ? "" : "s"}`

/**
 * Describe where a key is assigned: names for one or two workspaces or a
 * single preset, counts otherwise.
 */
export function describeAssignments(
  keyBindings: readonly AgentProviderKeyBindingRead[],
  names: TargetNames
): string {
  const workspaceBindings = keyBindings.filter((binding) => !binding.preset_id)
  const presetCount = keyBindings.length - workspaceBindings.length
  if (!keyBindings.length) {
    return "Unset"
  }
  if (!presetCount && workspaceBindings.length <= 2) {
    return workspaceBindings
      .map((binding) => targetName(binding, names))
      .join(", ")
  }
  const [only] = keyBindings
  if (!workspaceBindings.length && presetCount === 1 && only) {
    return `${targetName(only, names)} (preset)`
  }
  return [
    workspaceBindings.length
      ? plural(workspaceBindings.length, "workspace")
      : "",
    presetCount ? plural(presetCount, "preset") : "",
  ]
    .filter(Boolean)
    .join(" · ")
}

/** Where the key a run would use comes from. */
export type ResolvedKeySource =
  | "preset"
  | "workspace"
  | "default"
  | "missing"
  | "repair"

/** The key a run in a workspace, or one of its presets, would use. */
export interface ResolvedKey {
  source: ResolvedKeySource
  /** Set for preset and workspace keys, including one that needs repair. */
  key?: AgentProviderKeyRead
}

/**
 * Resolve the key a run would use, as the platform does: the preset's key,
 * else the workspace's, else the organization's credentials when the
 * workspace allows them. A bound key that cannot be decrypted needs repair.
 */
export function resolveKey({
  bindings,
  keysById,
  target,
  provider,
  allowsDefault,
  defaultConfigured,
}: {
  bindings: readonly AgentProviderKeyBindingRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  target: KeyTarget
  provider: string
  allowsDefault: boolean
  defaultConfigured: boolean
}): ResolvedKey {
  const presetBinding = target.presetId
    ? findBinding(bindings, target, provider)
    : undefined
  const workspaceBinding = findBinding(
    bindings,
    { workspaceId: target.workspaceId, presetId: null },
    provider
  )
  const binding = presetBinding ?? workspaceBinding
  const key = binding ? keysById.get(binding.key_id) : undefined
  if (key) {
    if (key.is_corrupted) {
      return { source: "repair", key }
    }
    return { source: presetBinding ? "preset" : "workspace", key }
  }
  if (allowsDefault && defaultConfigured) {
    return { source: "default" }
  }
  return { source: "missing" }
}
