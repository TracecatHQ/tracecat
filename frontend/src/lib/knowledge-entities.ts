import type { KnowledgeEntity } from "@/client"
import { parseJson } from "@/lib/json"
import { KNOWLEDGE_ENTITY_TYPES } from "@/lib/knowledge"
import { isKeyOf } from "@/lib/triage"

/** Something wrong on one line of the entities text. */
export interface EntityProblem {
  /** 1-based, counting blank lines, as the editor numbers them. */
  line: number
  message: string
}

/** An entity the API refused, kept until that entity is edited. */
export interface RefusedEntity extends KnowledgeEntity {
  message: string
}

/** Entities as JSON Lines: one object per line. Empty when there are none. */
export function formatEntities(entities: readonly KnowledgeEntity[]): string {
  return entities
    .map(
      ({ type, value }) =>
        `{"type": ${JSON.stringify(type)}, "value": ${JSON.stringify(value)}}`
    )
    .join("\n")
}

/** What is wrong with one line, or the entity it holds. */
function readLine(line: string): KnowledgeEntity | string {
  if (/^[[\]]/.test(line)) {
    return "Remove the square brackets. Write one entity per line."
  }
  if (line.endsWith(",")) {
    return "Remove the comma at the end of the line."
  }
  let item: unknown
  try {
    item = parseJson(line)
  } catch {
    return "This is not valid JSON. Check for a missing comma, quote or brace."
  }
  if (typeof item !== "object" || item === null) {
    return 'Write each entity as {"type": "...", "value": "..."}.'
  }
  const extra = Object.keys(item).find((key) => !/^(type|value)$/.test(key))
  if (extra !== undefined) {
    return `"${extra}" is not a key here. Use "type" and "value".`
  }
  const type = "type" in item ? item.type : undefined
  if (typeof type !== "string" || type === "") {
    return '"type" is missing.'
  }
  if (!isKeyOf(KNOWLEDGE_ENTITY_TYPES, type)) {
    return `"${type}" is not an entity type.`
  }
  const value = "value" in item ? item.value : undefined
  if (value !== undefined && typeof value !== "string") {
    return '"value" must be text in quotes.'
  }
  const trimmed = value?.trim()
  return trimmed ? { type, value: trimmed } : '"value" is missing.'
}

/**
 * Read the entities, one per line, skipping blank lines. `entities` is null
 * while any line cannot be sent; entities the API refused are sent again, since
 * it has the last word.
 */
export function parseEntities(
  text: string,
  refused: readonly RefusedEntity[] = []
): { entities: KnowledgeEntity[] | null; problems: EntityProblem[] } {
  const entities: KnowledgeEntity[] = []
  const problems: EntityProblem[] = []
  let isReadable = true
  text.split("\n").forEach((raw, index) => {
    const content = raw.trim()
    if (!content) {
      return
    }
    const line = index + 1
    const entity = readLine(content)
    if (typeof entity === "string") {
      isReadable = false
      problems.push({ line, message: entity })
      return
    }
    entities.push(entity)
    const refusal = refused.find(
      ({ type, value }) => type === entity.type && value === entity.value
    )
    if (refusal) {
      problems.push({ line, message: refusal.message })
    }
  })
  return { entities: isReadable ? entities : null, problems }
}
