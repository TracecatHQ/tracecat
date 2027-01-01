import { jsonLanguage } from "@codemirror/lang-json"
import type { KnowledgeEntity } from "@/client"
import { parseJson } from "@/lib/json"
import { KNOWLEDGE_ENTITY_TYPES } from "@/lib/knowledge"
import { isKeyOf } from "@/lib/triage"

/** Something wrong in the entities JSON, and where it is in the text. */
export interface EntityProblem {
  from: number
  to: number
  /** 1-based line the problem starts on. */
  line: number
  /** Position in the array, or null when the text as a whole is at fault. */
  index: number | null
  message: string
}

/** An entity the API refused, kept until that entity is edited. */
export interface RefusedEntity extends KnowledgeEntity {
  message: string
}

/** Entities as editable JSON, one per line. Empty when there are none. */
export function formatEntities(entities: readonly KnowledgeEntity[]): string {
  if (entities.length === 0) {
    return ""
  }
  const lines = entities.map(
    ({ type, value }) =>
      `  {"type": ${JSON.stringify(type)}, "value": ${JSON.stringify(value)}}`
  )
  return `[\n${lines.join(",\n")}\n]`
}

interface Span {
  from: number
  to: number
}

/** Where each item of the top-level array sits in the text. */
function itemSpans(text: string): Span[] {
  const array = jsonLanguage.parser.parse(text).topNode.getChild("Array")
  const spans: Span[] = []
  for (let node = array?.firstChild; node; node = node.nextSibling) {
    // Values are named nodes; brackets and commas are not.
    if (/^[A-Z]/.test(node.name)) {
      spans.push({ from: node.from, to: node.to })
    }
  }
  return spans
}

/** Where the JSON first breaks. */
function syntaxErrorSpan(text: string): Span {
  let found: Span | undefined
  jsonLanguage.parser.parse(text).iterate({
    enter: (node) => {
      if (!found && node.type.isError) {
        found = { from: node.from, to: node.to }
      }
      return !found
    },
  })
  return found ?? { from: text.length, to: text.length }
}

/** What is wrong with one item, or the entity it holds. */
function readEntity(item: unknown): KnowledgeEntity | string {
  if (typeof item !== "object" || item === null || Array.isArray(item)) {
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
 * Read the entities JSON. `entities` is null while anything in the text cannot
 * be sent; entities the API refused are sent again, since it has the last word.
 */
export function parseEntities(
  text: string,
  refused: readonly RefusedEntity[] = []
): { entities: KnowledgeEntity[] | null; problems: EntityProblem[] } {
  if (!text.trim()) {
    return { entities: [], problems: [] }
  }
  const problemAt = (
    { from, to }: Span,
    index: number | null,
    message: string
  ): EntityProblem => ({
    from,
    to,
    line: text.slice(0, from).split("\n").length,
    index,
    message,
  })

  let parsed: unknown
  try {
    parsed = parseJson(text)
  } catch {
    const problem = problemAt(
      syntaxErrorSpan(text),
      null,
      "This is not valid JSON. Check for a missing comma, quote or bracket."
    )
    return { entities: null, problems: [problem] }
  }
  if (!Array.isArray(parsed)) {
    const all = { from: 0, to: text.length }
    return {
      entities: null,
      problems: [problemAt(all, null, "Put the entities in a list: [ ... ].")],
    }
  }

  const items: unknown[] = parsed
  const spans = itemSpans(text)
  const entities: KnowledgeEntity[] = []
  const problems: EntityProblem[] = []
  items.forEach((item, index) => {
    const span = spans[index] ?? { from: 0, to: 0 }
    const entity = readEntity(item)
    if (typeof entity === "string") {
      problems.push(problemAt(span, index, entity))
      return
    }
    entities.push(entity)
    const refusal = refused.find(
      ({ type, value }) => type === entity.type && value === entity.value
    )
    if (refusal) {
      problems.push(problemAt(span, index, refusal.message))
    }
  })
  return {
    entities: entities.length === items.length ? entities : null,
    problems,
  }
}
