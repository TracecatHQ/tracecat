/** A generated resource tool name split into the parts chat display needs. */
export type ResourceToolNameParts = {
  kind: string
  slug: string
  operation: string
}

/** `resource.<kind>.<slug>_<8 hex of the resource ID>.<operation>` */
const RESOURCE_TOOL_NAME =
  /^resource\.([a-z]+)\.([a-z0-9_]+)_[0-9a-f]{8}\.([a-z_]+)$/

/** Split a generated resource tool name, or null for any other tool. */
export function parseResourceToolName(
  name: string
): ResourceToolNameParts | null {
  const match = RESOURCE_TOOL_NAME.exec(name)
  if (!match) {
    return null
  }
  const [, kind, slug, operation] = match
  return { kind, slug, operation }
}

/** Whether a tool name is a generated resource tool's. */
export function isResourceToolName(name: string): boolean {
  return RESOURCE_TOOL_NAME.test(name)
}
