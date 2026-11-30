import { isMap } from "yaml"
import type { ResourceAccess } from "@/client"
import {
  readFrontmatterMetadataEntry,
  writeFrontmatterMetadataEntry,
} from "@/lib/skill-tools"

// Keep in sync with MAX_SKILL_RESOURCES in tracecat/agent/skill/types.py.
export const MAX_SKILL_RESOURCES = 16

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** Resources a skill declares in `metadata.resources`. */
export type SkillResourceDeclarations = {
  tables: Array<{ name: string; access: ResourceAccess }>
  cases: Array<{ id: string; access: ResourceAccess }>
}

/** Parsed `metadata.resources` state from raw skill frontmatter YAML. */
export type SkillFrontmatterResourcesState =
  | { valid: true; resources: SkillResourceDeclarations }
  | { valid: false; message: string }

const INVALID =
  "metadata.resources must list tables by name and cases by id. Fix it in the YAML editor."

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function parseAccess(value: unknown): ResourceAccess | null {
  if (value === undefined) return "read"
  return value === "read" || value === "write" ? value : null
}

/** Parse one entry list, or null if any entry breaks the backend model. */
function parseEntries<K extends "name" | "id">(
  raw: unknown,
  key: K,
  isValid: (value: string) => boolean
): Array<Record<K, string> & { access: ResourceAccess }> | null {
  if (raw === undefined || raw === null) return []
  if (!Array.isArray(raw) || raw.length > MAX_SKILL_RESOURCES) return null
  const entries: Array<Record<K, string> & { access: ResourceAccess }> = []
  for (const entry of raw) {
    if (!isRecord(entry)) return null
    if (Object.keys(entry).some((field) => field !== key && field !== "access"))
      return null
    const value = entry[key]
    const access = parseAccess(entry.access)
    if (typeof value !== "string" || !isValid(value) || access === null)
      return null
    entries.push({ [key]: value, access } as Record<K, string> & {
      access: ResourceAccess
    })
  }
  return entries
}

/** Read resource declarations without changing the user's raw frontmatter. */
export function readSkillFrontmatterResources(
  frontmatter: string
): SkillFrontmatterResourcesState {
  const entry = readFrontmatterMetadataEntry(frontmatter, "resources")
  if (!entry.ok) return { valid: false, message: entry.message }
  if (entry.node === undefined || entry.node === null) {
    return { valid: true, resources: { tables: [], cases: [] } }
  }
  if (!isMap(entry.node)) return { valid: false, message: INVALID }
  const raw: unknown = entry.node.toJSON()
  if (
    !isRecord(raw) ||
    Object.keys(raw).some((field) => field !== "tables" && field !== "cases")
  ) {
    return { valid: false, message: INVALID }
  }
  const tables = parseEntries(
    raw.tables,
    "name",
    (name) => name.length > 0 && name.length <= 255
  )
  const cases = parseEntries(raw.cases, "id", (id) => UUID_RE.test(id))
  if (!tables || !cases) return { valid: false, message: INVALID }
  return { valid: true, resources: { tables, cases } }
}

/** Replace only `metadata.resources`, preserving unrelated YAML source. */
export function updateSkillFrontmatterResources(
  frontmatter: string,
  resources: SkillResourceDeclarations
): string {
  const state = readSkillFrontmatterResources(frontmatter)
  if (!state.valid) throw new Error(state.message)
  const value: Partial<SkillResourceDeclarations> = {}
  if (resources.tables.length > 0) value.tables = resources.tables
  if (resources.cases.length > 0) value.cases = resources.cases
  return writeFrontmatterMetadataEntry(
    frontmatter,
    "resources",
    JSON.stringify(value)
  )
}
