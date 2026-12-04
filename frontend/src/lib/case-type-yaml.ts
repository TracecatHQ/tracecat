import type { Diagnostic } from "@codemirror/lint"
import {
  isMap,
  isNode,
  isScalar,
  type ParsedNode,
  parseDocument,
  stringify,
} from "yaml"
import type { CaseTypeDefinition_Input, CaseTypeRead } from "@/client"
import { isValidIconName } from "@/components/dynamic-lucide-icon"

/** Longest case type name the API accepts. */
export const CASE_TYPE_NAME_MAX_LENGTH = 64

const REF_PATTERN = /^[a-z][a-z0-9_]{0,63}$/
const ICON_PREFIX = "lucide:"
const ICON_COLOR_PATTERN = /^#[0-9a-fA-F]{6}$/
const DEFINITION_KEYS = ["fields", "tables", "task_groups", "tasks"] as const
const KEYS: readonly string[] = [
  "ref",
  "name",
  "description",
  "icon",
  "icon_color",
  ...DEFINITION_KEYS,
]

/** A case type as the YAML editor reads it. */
export interface CaseTypeDraft {
  ref: string
  name: string
  description: string | null
  icon: string | null
  icon_color: string | null
  definition: CaseTypeDefinition_Input
}

/** YAML a new case type starts from. */
export const CASE_TYPE_YAML_TEMPLATE = `ref: phishing
name: Phishing
description: Reported phishing email.
icon: lucide:mail-warning
icon_color: "#ef4444"
fields: []
tables: []
task_groups:
  - title: Triage
    tasks:
      - title: Review the report
        priority: high
tasks: []
`

/** The lucide icon name in a stored `lucide:<name>` value, if it is one. */
export function caseTypeIconName(
  icon: string | null | undefined
): string | null {
  return icon?.startsWith(ICON_PREFIX) ? icon.slice(ICON_PREFIX.length) : null
}

/** Write a saved case type as the YAML the editor opens with. */
export function caseTypeToYaml(caseType: CaseTypeRead): string {
  const { fields, tables, task_groups, tasks } = caseType.definition
  const document: Record<string, unknown> = {
    ref: caseType.ref,
    name: caseType.name,
  }
  if (caseType.description) {
    document.description = caseType.description
  }
  if (caseType.icon) {
    document.icon = caseType.icon
  }
  if (caseType.icon_color) {
    document.icon_color = caseType.icon_color
  }
  document.fields = fields ?? []
  document.tables = tables ?? []
  document.task_groups = task_groups ?? []
  document.tasks = tasks ?? []
  return stringify(document, { lineWidth: 0 })
}

function lineEnd(text: string, from: number): number {
  const index = text.indexOf("\n", from)
  return index === -1 ? text.length : index
}

/**
 * Read the editor's YAML as a case type. Syntax errors and invalid top-level
 * values come back as problems on the text that caused them, and `draft` is
 * then `null`. With `lockedRef`, a different `ref` is a problem.
 */
export function parseCaseTypeYaml(
  text: string,
  lockedRef?: string
): { draft: CaseTypeDraft | null; problems: Diagnostic[] } {
  const document = parseDocument(text)
  if (document.errors.length > 0) {
    return {
      draft: null,
      problems: document.errors.map((error) => {
        const from = Math.min(error.pos[0], text.length)
        return {
          severity: "error",
          // The parser appends a code frame after the first line.
          message: error.message.split("\n")[0],
          from,
          to: Math.max(from, Math.min(error.pos[1], lineEnd(text, from))),
        }
      }),
    }
  }
  const firstLine = { from: 0, to: lineEnd(text, 0) }
  let value: unknown
  try {
    value = document.toJS()
  } catch (error) {
    const message =
      error instanceof Error
        ? error.message.split("\n")[0]
        : "The YAML could not be read."
    return {
      draft: null,
      problems: [{ severity: "error", message, ...firstLine }],
    }
  }
  const root = document.contents
  if (
    !isMap(root) ||
    typeof value !== "object" ||
    value === null ||
    Array.isArray(value)
  ) {
    return {
      draft: null,
      problems: [
        {
          severity: "error",
          message: "A case type is a mapping with keys such as ref and name.",
          ...firstLine,
        },
      ],
    }
  }
  const data = value as Record<string, unknown>
  const pairs = root.items
  const problems: Diagnostic[] = []
  function report(key: string | null, message: string) {
    const pair = pairs.find(
      (item) => isScalar(item.key) && String(item.key.value) === key
    )
    if (!pair) {
      problems.push({ severity: "error", message, ...firstLine })
      return
    }
    const from = (pair.key as ParsedNode).range[0]
    const node = pair.value as ParsedNode | null
    problems.push({
      severity: "error",
      message,
      from,
      to: node ? node.range[1] : lineEnd(text, from),
    })
  }

  for (const key of Object.keys(data)) {
    if (!KEYS.includes(key)) {
      report(key, `Unknown key "${key}". Use ${KEYS.join(", ")}.`)
    }
  }

  const { ref, name, description, icon, icon_color: iconColor } = data
  if (typeof ref !== "string" || !REF_PATTERN.test(ref)) {
    report(
      "ref",
      "ref is required: a lowercase letter, then up to 63 lowercase letters, digits, or underscores."
    )
  } else if (lockedRef !== undefined && ref !== lockedRef) {
    report("ref", `ref cannot change. Keep it as ${lockedRef}.`)
  }
  if (typeof name !== "string" || name.trim() === "") {
    report("name", "name is required.")
  } else if (name.length > CASE_TYPE_NAME_MAX_LENGTH) {
    report(
      "name",
      `name holds at most ${CASE_TYPE_NAME_MAX_LENGTH} characters; this one has ${name.length}.`
    )
  }
  if (description != null && typeof description !== "string") {
    report("description", "description must be text.")
  }
  if (icon != null) {
    const iconName = typeof icon === "string" ? caseTypeIconName(icon) : null
    if (iconName === null) {
      report(
        "icon",
        "icon must be lucide:<icon name>, such as lucide:shield-check."
      )
    } else if (!/^[a-z0-9-]+$/.test(iconName) || !isValidIconName(iconName)) {
      report(
        "icon",
        `"${iconName}" is not a Lucide icon. See lucide.dev/icons.`
      )
    }
  }
  // An unquoted `#ef4444` is a YAML comment, so the key reads as empty.
  if (
    "icon_color" in data &&
    (typeof iconColor !== "string" || !ICON_COLOR_PATTERN.test(iconColor))
  ) {
    report(
      "icon_color",
      'icon_color must be a quoted six-digit hex color, such as "#ef4444".'
    )
  }
  for (const key of DEFINITION_KEYS) {
    if (data[key] != null && !Array.isArray(data[key])) {
      report(key, `${key} must be a list.`)
    }
  }
  if (problems.length > 0) {
    return { draft: null, problems }
  }
  return {
    draft: {
      ref: ref as string,
      name: (name as string).trim(),
      description:
        typeof description === "string" ? description.trim() || null : null,
      icon: typeof icon === "string" ? icon : null,
      icon_color: typeof iconColor === "string" ? iconColor : null,
      definition: {
        fields: (data.fields ?? []) as CaseTypeDefinition_Input["fields"],
        tables: (data.tables ?? []) as CaseTypeDefinition_Input["tables"],
        task_groups: (data.task_groups ??
          []) as CaseTypeDefinition_Input["task_groups"],
        tasks: (data.tasks ?? []) as CaseTypeDefinition_Input["tasks"],
      },
    },
    problems: [],
  }
}

/**
 * Character range of the value at `path` in the editor's YAML, for problems
 * the server reports by definition path. Falls back to the first line.
 */
export function caseTypeYamlRange(
  text: string,
  path: readonly (string | number)[]
): { from: number; to: number } {
  const document = parseDocument(text)
  for (let depth = path.length; depth > 0; depth--) {
    const node = document.getIn(path.slice(0, depth), true)
    if (isNode(node) && node.range) {
      const [from, to] = node.range
      return { from, to: Math.max(to, from + 1) }
    }
  }
  return { from: 0, to: lineEnd(text, 0) }
}
