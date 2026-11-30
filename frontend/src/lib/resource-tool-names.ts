/** A generated resource tool name split into its parts. */
export type ResourceToolNameParts = {
  kind: string
  slug: string
  /** First 8 hex of the resource ID's hash; survives a rename. */
  idHash: string
  operation: string
}

/** `resource.<kind>.<slug>_<8 hex of the resource ID>.<operation>` */
const RESOURCE_TOOL_NAME =
  /^resource\.([a-z]+)\.([a-z0-9_]+)_([0-9a-f]{8})\.([a-z_]+)$/

/** Split a generated resource tool name, or null for any other tool. */
export function parseResourceToolName(
  name: string
): ResourceToolNameParts | null {
  const match = RESOURCE_TOOL_NAME.exec(name)
  if (!match) {
    return null
  }
  const [, kind, slug, idHash, operation] = match
  return { kind, slug, idHash, operation }
}

/**
 * Rename-safe key of a resource tool name: kind, ID hash and operation, so a
 * rule saved under a table's old name still matches. Null for other tools.
 */
export function resourceToolKey(name: string): string | null {
  const parts = parseResourceToolName(name)
  return parts ? `${parts.kind}.${parts.idHash}.${parts.operation}` : null
}
