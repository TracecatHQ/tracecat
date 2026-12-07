import { isMap } from "yaml"
import {
  $SkillResources,
  $SkillTableResource,
  type ResourceAccess,
} from "@/client"
import {
  readFrontmatterMetadataEntry,
  writeFrontmatterMetadataEntry,
} from "@/lib/skill-tools"

/** Per-kind cap, from the backend's `SkillResources` model. */
export const MAX_SKILL_RESOURCES = $SkillResources.properties.cases.maxItems

const TABLE_NAME = $SkillTableResource.properties.name
const TABLE_NAME_RE = new RegExp(TABLE_NAME.pattern)

const HYPHENATED_UUID =
  "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
/** The case ID forms the backend's `uuid.UUID` field parses. */
const UUID_RE = new RegExp(
  `^(?:[0-9a-fA-F]{32}|(?:urn:uuid:)?${HYPHENATED_UUID}|\\{${HYPHENATED_UUID}\\})$`
)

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

/** The canonical lowercase hyphenated form of a case ID the backend accepts. */
function canonicalUuid(value: string): string | null {
  if (!UUID_RE.test(value)) return null
  const hex = value
    .replace(/^urn:uuid:/, "")
    .replace(/[{}-]/g, "")
    .toLowerCase()
  return [
    hex.slice(0, 8),
    hex.slice(8, 12),
    hex.slice(12, 16),
    hex.slice(16, 20),
    hex.slice(20),
  ].join("-")
}

/** Parse one entry list, or null if any entry breaks the backend model. */
function parseEntries<K extends "name" | "id">(
  raw: unknown,
  key: K,
  normalize: (value: string) => string | null
): Array<Record<K, string> & { access: ResourceAccess }> | null {
  // An explicit null is invalid for the backend, unlike an omitted list.
  if (raw === undefined) return []
  if (!Array.isArray(raw) || raw.length > MAX_SKILL_RESOURCES) return null
  const entries: Array<Record<K, string> & { access: ResourceAccess }> = []
  for (const entry of raw) {
    if (!isRecord(entry)) return null
    if (Object.keys(entry).some((field) => field !== key && field !== "access"))
      return null
    const field = entry[key]
    const value = typeof field === "string" ? normalize(field) : null
    const access = parseAccess(entry.access)
    if (value === null || access === null) return null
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
  const tables = parseEntries(raw.tables, "name", (name) =>
    name.length <= TABLE_NAME.maxLength && TABLE_NAME_RE.test(name)
      ? name
      : null
  )
  const cases = parseEntries(raw.cases, "id", canonicalUuid)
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
