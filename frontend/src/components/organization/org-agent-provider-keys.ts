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

/** A choice that blocks the organization's default credentials. */
export const BLOCK_DEFAULT = "__block__"

/** A key ID, {@link BLOCK_DEFAULT}, or null to inherit. */
export type KeyChoice = string | null

/** Return a target's current choice for a provider. */
export function targetChoice(
  bindings: readonly AgentProviderKeyBindingRead[],
  target: KeyTarget,
  provider: string
): KeyChoice {
  const binding = findBinding(bindings, target, provider)
  if (!binding) {
    return null
  }
  return binding.key_id ?? BLOCK_DEFAULT
}

/**
 * Give a target a key, a block on the default credentials, or nothing for a
 * provider, with one write: create a binding, swap it, or delete it.
 */
export async function setTargetKey(
  bindings: readonly AgentProviderKeyBindingRead[],
  target: KeyTarget,
  provider: string,
  choice: KeyChoice
): Promise<void> {
  const binding = findBinding(bindings, target, provider)
  if (targetChoice(bindings, target, provider) === choice) {
    return
  }
  if (choice === null) {
    if (binding) {
      await deleteAgentProviderKeyBinding({ bindingId: binding.id })
    }
    return
  }
  const keyId = choice === BLOCK_DEFAULT ? null : choice
  if (binding) {
    await replaceAgentProviderKeyBindingKey({
      bindingId: binding.id,
      requestBody: { key_id: keyId },
    })
    return
  }
  await createAgentProviderKeyBinding({
    requestBody: {
      key_id: keyId,
      provider,
      workspace_id: target.workspaceId,
      preset_id: target.presetId,
    },
  })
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
  | "blocked"
  | "missing"
  | "repair"

/** The key a run in a workspace, or one of its presets, would use. */
export interface ResolvedKey {
  source: ResolvedKeySource
  /** Set for preset and workspace keys, including one that needs repair. */
  key?: AgentProviderKeyRead
  /** Whether the binding that decided it is the preset's, not the workspace's. */
  fromPreset?: boolean
}

/**
 * Resolve the key a run would use, as the platform does: the preset's
 * binding, else the workspace's, decides; a binding without a key blocks the
 * organization's credentials. With no binding, the organization's credentials
 * apply. A bound key that cannot be decrypted needs repair.
 */
export function resolveKey({
  bindings,
  keysById,
  target,
  provider,
  defaultConfigured,
}: {
  bindings: readonly AgentProviderKeyBindingRead[]
  keysById: ReadonlyMap<string, AgentProviderKeyRead>
  target: KeyTarget
  provider: string
  defaultConfigured: boolean
}): ResolvedKey {
  const presetBinding = target.presetId
    ? findBinding(bindings, target, provider)
    : undefined
  const binding =
    presetBinding ??
    findBinding(
      bindings,
      { workspaceId: target.workspaceId, presetId: null },
      provider
    )
  const fromPreset = Boolean(presetBinding)
  if (binding) {
    if (!binding.key_id) {
      return { source: "blocked", fromPreset }
    }
    const key = keysById.get(binding.key_id)
    if (!key) {
      return { source: "missing", fromPreset }
    }
    if (key.is_corrupted) {
      return { source: "repair", key, fromPreset }
    }
    return { source: fromPreset ? "preset" : "workspace", key, fromPreset }
  }
  return { source: defaultConfigured ? "default" : "missing" }
}
