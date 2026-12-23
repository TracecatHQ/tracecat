import type { MCPHeaderPatch } from "@/client/types.gen"

/** A header the user is adding in the edit dialog. */
export type McpHeaderDraftRow = {
  id: string
  name: string
  value: string
}

/**
 * Unsaved changes to an MCP integration's stored HTTP headers.
 *
 * Stored values are write-only, so the draft only records what changes:
 * headers left out of it keep their stored values on save.
 */
export type McpHeaderDraft = {
  /** New values for stored headers, keyed by the stored header name. */
  replaced: Record<string, string>
  /** Stored header names to delete. */
  removed: string[]
  /** Headers that are not stored yet. */
  added: McpHeaderDraftRow[]
}

/** A draft with no changes. */
export const EMPTY_MCP_HEADER_DRAFT: McpHeaderDraft = {
  replaced: {},
  removed: [],
  added: [],
}

/** Whether the draft changes anything about the stored headers. */
export function isMcpHeaderDraftDirty(draft: McpHeaderDraft): boolean {
  return (
    Object.keys(draft.replaced).length > 0 ||
    draft.removed.length > 0 ||
    draft.added.length > 0
  )
}

/**
 * Validate a draft against the stored header names.
 *
 * Returns the first problem as a message, or `null` when the draft can be
 * saved. `required` enforces that at least one header remains (API key auth).
 */
export function validateMcpHeaderDraft(
  draft: McpHeaderDraft,
  storedNames: string[],
  { required }: { required: boolean }
): string | null {
  const removed = new Set(draft.removed)
  const names = new Set<string>()
  for (const name of storedNames) {
    if (removed.has(name)) {
      continue
    }
    if (name in draft.replaced && draft.replaced[name].trim() === "") {
      return `Enter a new value for ${name}, or cancel the replacement`
    }
    names.add(name.toLowerCase())
  }
  for (const row of draft.added) {
    const name = row.name.trim()
    if (name === "" || row.value.trim() === "") {
      return "New headers need both a name and a value"
    }
    if (names.has(name.toLowerCase())) {
      return `Header ${name} is already set`
    }
    names.add(name.toLowerCase())
  }
  if (required && names.size === 0) {
    return "At least one header is required for API key authentication"
  }
  return null
}

/**
 * Convert a draft into the per-header patch the API merges into the stored
 * headers. Returns `undefined` when nothing changed, so stored headers are
 * left untouched.
 */
export function buildMcpHeaderPatch(
  draft: McpHeaderDraft,
  storedNames: string[]
): MCPHeaderPatch | undefined {
  const stored = new Set(storedNames)
  const removed = draft.removed.filter((name) => stored.has(name))
  const removedSet = new Set(removed)
  const set: Record<string, string> = {}
  for (const [name, value] of Object.entries(draft.replaced)) {
    if (stored.has(name) && !removedSet.has(name)) {
      set[name] = value.trim()
    }
  }
  for (const row of draft.added) {
    set[row.name.trim()] = row.value.trim()
  }
  const setFolded = new Set(Object.keys(set).map((name) => name.toLowerCase()))
  const remove = removed.filter((name) => !setFolded.has(name.toLowerCase()))
  if (remove.length === 0 && Object.keys(set).length === 0) {
    return undefined
  }
  return { set, remove }
}
