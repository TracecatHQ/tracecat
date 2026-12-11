import type { Diagnostic } from "@codemirror/lint"
import {
  Document,
  isMap,
  isNode,
  isScalar,
  type Pair,
  parseDocument,
  visit,
} from "yaml"
import { z } from "zod"
import {
  $CasePriority,
  type CasePriority,
  type CaseTypeDefinition_Input,
  type CaseTypeRead,
  type CaseTypeTask,
  type CaseTypeTaskGroup_Input,
} from "@/client"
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

interface SerializedCaseTypeDocument {
  ref: string
  name: string
  description?: string
  icon?: string
  icon_color?: string
  fields: string[]
  tables: string[]
  task_groups: CaseTypeTaskGroup_Input[]
  tasks: CaseTypeTask[]
}

type PathErrorReporter = (
  path: readonly (string | number)[],
  message: string
) => void

const [FIRST_PRIORITY, ...OTHER_PRIORITIES] = $CasePriority.enum
const CasePrioritySchema: z.ZodType<CasePriority> = z.enum([
  FIRST_PRIORITY,
  ...OTHER_PRIORITIES,
])

const CaseTypeTaskSchema: z.ZodType<CaseTypeTask> = z
  .object({
    title: z.string(),
    description: z.string().nullable().optional(),
    priority: CasePrioritySchema.optional(),
    response_action: z.string().nullable().optional(),
    args: z.record(z.unknown()).nullable().optional(),
  })
  .strict()

const CaseTypeTaskGroupSchema: z.ZodType<CaseTypeTaskGroup_Input> = z
  .object({
    title: z.string(),
    tasks: z.array(CaseTypeTaskSchema).optional(),
  })
  .strict()

const CaseTypeStringListSchema = z.array(z.string())
const CaseTypeTaskListSchema = z.array(CaseTypeTaskSchema)
const CaseTypeTaskGroupListSchema = z.array(CaseTypeTaskGroupSchema)

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function parseDefinitionList<T>(
  value: unknown,
  key: (typeof DEFINITION_KEYS)[number],
  schema: z.ZodType<T[]>,
  onError?: PathErrorReporter
): T[] | null {
  if (value === undefined || value === null) {
    return []
  }
  if (!Array.isArray(value)) {
    onError?.([key], `${key} must be a list.`)
    return null
  }
  const parsed = schema.safeParse(value)
  if (!parsed.success) {
    for (const issue of parsed.error.issues) {
      onError?.([key, ...issue.path], issue.message)
    }
    return null
  }
  return parsed.data
}

/** Parse an unknown YAML value as a list of case type tasks. */
export function parseCaseTypeTasks(value: unknown): CaseTypeTask[] | null {
  if (!Array.isArray(value)) {
    return null
  }
  const parsed = CaseTypeTaskListSchema.safeParse(value)
  return parsed.success ? parsed.data : null
}

/** Parse an unknown YAML value as a list of case type task groups. */
export function parseCaseTypeTaskGroups(
  value: unknown
): CaseTypeTaskGroup_Input[] | null {
  if (!Array.isArray(value)) {
    return null
  }
  const parsed = CaseTypeTaskGroupListSchema.safeParse(value)
  return parsed.success ? parsed.data : null
}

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

/** Remove empty optional values from a task while preserving key order. */
export function compactCaseTypeTask(task: CaseTypeTask): CaseTypeTask {
  const compacted: Partial<CaseTypeTask> = {}
  for (const key of Object.keys(task)) {
    switch (key) {
      case "title":
        compacted.title = task.title
        break
      case "description":
        if (task.description) {
          compacted.description = task.description
        }
        break
      case "priority":
        if (task.priority && task.priority !== "unknown") {
          compacted.priority = task.priority
        }
        break
      case "response_action":
        if (task.response_action) {
          compacted.response_action = task.response_action
        }
        break
      case "args":
        if (task.args && Object.keys(task.args).length > 0) {
          compacted.args = task.args
        }
        break
    }
  }
  return { ...compacted, title: task.title }
}

/** Add inline comments to response action references found in a YAML document. */
export function commentResponseActions(
  doc: Document,
  titles: ReadonlyMap<string, string>
): void {
  visit(doc, {
    Pair(_key, pair: Pair) {
      if (
        !isScalar(pair.key) ||
        pair.key.value !== "response_action" ||
        !isScalar(pair.value) ||
        typeof pair.value.value !== "string"
      ) {
        return
      }
      const title = titles.get(pair.value.value)
      if (title !== undefined) {
        pair.value.comment = ` ${title.replace(/[\r\n]+/g, " ")}`
      }
    },
  })
}

/** The lucide icon name in a stored `lucide:<name>` value, if it is one. */
export function caseTypeIconName(
  icon: string | null | undefined
): string | null {
  return icon?.startsWith(ICON_PREFIX) ? icon.slice(ICON_PREFIX.length) : null
}

/** Write a case type draft as editor YAML. */
export function caseTypeDraftToYaml(
  draft: CaseTypeDraft,
  actionTitles?: ReadonlyMap<string, string>
): string {
  const { fields, tables, task_groups, tasks } = draft.definition
  const compactTaskGroups = (task_groups ?? []).map((group) => {
    if (!group.tasks) {
      return group
    }
    return { ...group, tasks: group.tasks.map(compactCaseTypeTask) }
  })
  const document: SerializedCaseTypeDocument = {
    ref: draft.ref,
    name: draft.name,
    ...(draft.description ? { description: draft.description } : {}),
    ...(draft.icon ? { icon: draft.icon } : {}),
    ...(draft.icon_color ? { icon_color: draft.icon_color } : {}),
    fields: fields ?? [],
    tables: tables ?? [],
    task_groups: compactTaskGroups,
    tasks: (tasks ?? []).map(compactCaseTypeTask),
  }
  const doc = new Document(document)
  if (actionTitles) {
    commentResponseActions(doc, actionTitles)
  }
  return doc.toString({ lineWidth: 0 })
}

/** Read draft values without normalizing metadata; validates definition lists and returns `null` if invalid. */
export function readCaseTypeYamlDraft(text: string): CaseTypeDraft | null {
  const document = parseDocument(text)
  if (document.errors.length > 0 || !isMap(document.contents)) {
    return null
  }

  let value: unknown
  try {
    value = document.toJS()
  } catch {
    return null
  }
  if (!isRecord(value)) {
    return null
  }
  for (const key of DEFINITION_KEYS) {
    if (Object.hasOwn(value, key) && !Array.isArray(value[key])) {
      return null
    }
  }
  const fields = parseDefinitionList(
    value.fields,
    "fields",
    CaseTypeStringListSchema
  )
  const tables = parseDefinitionList(
    value.tables,
    "tables",
    CaseTypeStringListSchema
  )
  const taskGroups = parseDefinitionList(
    value.task_groups,
    "task_groups",
    CaseTypeTaskGroupListSchema
  )
  const tasks = parseDefinitionList(
    value.tasks,
    "tasks",
    CaseTypeTaskListSchema
  )
  if (
    fields === null ||
    tables === null ||
    taskGroups === null ||
    tasks === null
  ) {
    return null
  }

  function textValue(key: "ref" | "name"): string {
    const node = document.get(key, true)
    return isScalar(node) && node.value != null ? String(node.value) : ""
  }

  const { description, icon, icon_color: iconColor } = value
  return {
    ref: textValue("ref"),
    name: textValue("name"),
    description: typeof description === "string" ? description : null,
    icon: typeof icon === "string" ? icon : null,
    icon_color: typeof iconColor === "string" ? iconColor : null,
    definition: {
      fields,
      tables,
      task_groups: taskGroups,
      tasks,
    },
  }
}

/** Write a saved case type as the YAML the editor opens with. */
export function caseTypeToYaml(
  caseType: CaseTypeRead,
  actionTitles?: ReadonlyMap<string, string>
): string {
  const { fields, tables, task_groups, tasks } = caseType.definition
  return caseTypeDraftToYaml(
    {
      ref: caseType.ref,
      name: caseType.name,
      description: caseType.description ?? null,
      icon: caseType.icon ?? null,
      icon_color: caseType.icon_color ?? null,
      definition: { fields, tables, task_groups, tasks },
    },
    actionTitles
  )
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
  if (!isMap(root) || !isRecord(value)) {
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
  const pairs = root.items
  const problems: Diagnostic[] = []
  function report(key: string | null, message: string) {
    const pair = pairs.find(
      (item) => isScalar(item.key) && String(item.key.value) === key
    )
    if (!pair || !isNode(pair.key) || !pair.key.range) {
      problems.push({ severity: "error", message, ...firstLine })
      return
    }
    const from = pair.key.range[0]
    const to =
      isNode(pair.value) && pair.value.range
        ? pair.value.range[1]
        : lineEnd(text, from)
    problems.push({
      severity: "error",
      message,
      from,
      to,
    })
  }
  function reportPath(path: readonly (string | number)[], message: string) {
    if (path.length === 1 && typeof path[0] === "string") {
      report(path[0], message)
      return
    }
    problems.push({
      severity: "error",
      message,
      ...documentRangeForPath(document, text, path),
    })
  }

  for (const key of Object.keys(value)) {
    if (!KEYS.includes(key)) {
      report(key, `Unknown key "${key}". Use ${KEYS.join(", ")}.`)
    }
  }

  const { ref, name, description, icon, icon_color: iconColor } = value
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
    "icon_color" in value &&
    (typeof iconColor !== "string" || !ICON_COLOR_PATTERN.test(iconColor))
  ) {
    report(
      "icon_color",
      'icon_color must be a quoted six-digit hex color, such as "#ef4444".'
    )
  }
  const fields = parseDefinitionList(
    value.fields,
    "fields",
    CaseTypeStringListSchema,
    reportPath
  )
  const tables = parseDefinitionList(
    value.tables,
    "tables",
    CaseTypeStringListSchema,
    reportPath
  )
  const taskGroups = parseDefinitionList(
    value.task_groups,
    "task_groups",
    CaseTypeTaskGroupListSchema,
    reportPath
  )
  const tasks = parseDefinitionList(
    value.tasks,
    "tasks",
    CaseTypeTaskListSchema,
    reportPath
  )
  if (
    problems.length > 0 ||
    typeof ref !== "string" ||
    typeof name !== "string" ||
    fields === null ||
    tables === null ||
    taskGroups === null ||
    tasks === null
  ) {
    return { draft: null, problems }
  }
  return {
    draft: {
      ref,
      name: name.trim(),
      description:
        typeof description === "string" ? description.trim() || null : null,
      icon: typeof icon === "string" ? icon : null,
      icon_color: typeof iconColor === "string" ? iconColor : null,
      definition: {
        fields,
        tables,
        task_groups: taskGroups,
        tasks,
      },
    },
    problems: [],
  }
}

function documentRangeForPath(
  document: Document,
  text: string,
  path: readonly (string | number)[]
): { from: number; to: number } {
  for (let depth = path.length; depth > 0; depth--) {
    const node = document.getIn(path.slice(0, depth), true)
    if (isNode(node) && node.range) {
      const [from, to] = node.range
      return { from, to: Math.max(to, from + 1) }
    }
  }
  return { from: 0, to: lineEnd(text, 0) }
}

/**
 * Character range of the value at `path` in the editor's YAML, for problems
 * the server reports by definition path. Falls back to the first line.
 */
export function caseTypeYamlRange(
  text: string,
  path: readonly (string | number)[]
): { from: number; to: number } {
  return documentRangeForPath(parseDocument(text), text, path)
}

const COPY_SUFFIX = " (copy)"
const REF_MAX_LENGTH = 64

/** A ref for a copy of `ref` that is not in `taken`, such as `phishing_copy`. */
export function duplicateCaseTypeRef(
  ref: string,
  taken: ReadonlySet<string>
): string {
  for (let attempt = 1; ; attempt++) {
    const suffix = attempt === 1 ? "_copy" : `_copy_${attempt}`
    const candidate = ref.slice(0, REF_MAX_LENGTH - suffix.length) + suffix
    if (!taken.has(candidate)) {
      return candidate
    }
  }
}

/** The name of a copy, cut to fit the name limit. */
export function duplicateCaseTypeName(name: string): string {
  const keep = CASE_TYPE_NAME_MAX_LENGTH - COPY_SUFFIX.length
  return name.slice(0, keep).trimEnd() + COPY_SUFFIX
}

/** YAML for a new case type copied from `caseType`, with a free ref. */
export function duplicateCaseTypeYaml(
  caseType: CaseTypeRead,
  takenRefs: ReadonlySet<string>,
  actionTitles?: ReadonlyMap<string, string>
): string {
  return caseTypeToYaml(
    {
      ...caseType,
      ref: duplicateCaseTypeRef(caseType.ref, takenRefs),
      name: duplicateCaseTypeName(caseType.name),
    },
    actionTitles
  )
}

/** One key of the case type YAML. */
export interface CaseTypeSchemaKey {
  key: string
  type: string
  required: boolean
  description: string
  /** YAML inserted when the key is picked. */
  snippet: string
}

/** Return schema keys not already declared at the top level of YAML text. */
export function missingCaseTypeKeys(
  text: string,
  keys: readonly CaseTypeSchemaKey[]
): CaseTypeSchemaKey[] {
  return keys.filter(({ key }) => {
    const escapedKey = key.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
    return !new RegExp(`^${escapedKey}\\s*:`, "m").test(text)
  })
}

/** Top-level keys of a case type. */
export const CASE_TYPE_SCHEMA_KEYS: readonly CaseTypeSchemaKey[] = [
  {
    key: "ref",
    type: "string",
    required: true,
    description:
      "Immutable slug used to create cases of this type. Lowercase letters, digits and underscores, at most 64.",
    snippet: "ref: ",
  },
  {
    key: "name",
    type: "string",
    required: true,
    description: `Display name, at most ${CASE_TYPE_NAME_MAX_LENGTH} characters.`,
    snippet: "name: ",
  },
  {
    key: "description",
    type: "string",
    required: false,
    description: "What a case of this type is for.",
    snippet: "description: ",
  },
  {
    key: "icon",
    type: "string",
    required: false,
    description: "A Lucide icon, such as lucide:shield-check.",
    snippet: "icon: lucide:",
  },
  {
    key: "icon_color",
    type: "string",
    required: false,
    description: 'Quoted hex color of the icon, such as "#ef4444".',
    snippet: 'icon_color: "#"',
  },
  {
    key: "fields",
    type: "list of field IDs",
    required: false,
    description: "Custom fields a case of this type shows. Others are hidden.",
    snippet: "fields:\n  - ",
  },
  {
    key: "tables",
    type: "list of table names",
    required: false,
    description: "Tables always shown on the case, even when empty.",
    snippet: "tables:\n  - ",
  },
  {
    key: "task_groups",
    type: "list of groups",
    required: false,
    description: "Groups of tasks, each with a title and tasks.",
    snippet: "task_groups:\n  - title: \n    tasks:\n      - title: ",
  },
  {
    key: "tasks",
    type: "list of tasks",
    required: false,
    description: "Tasks outside any group.",
    snippet: "tasks:\n  - title: ",
  },
]

/** Keys of a task in `tasks` or a group's `tasks`. */
export const CASE_TYPE_SCHEMA_TASK_KEYS: readonly CaseTypeSchemaKey[] = [
  {
    key: "title",
    type: "string",
    required: true,
    description: "May hold ${{ case.fields.<field> }}.",
    snippet: "title: ",
  },
  {
    key: "description",
    type: "string",
    required: false,
    description:
      "May hold ${{ case.fields.<field> }} and ${{ case.tables.<table> }}.",
    snippet: "description: ",
  },
  {
    key: "priority",
    type: "priority",
    required: false,
    description: "unknown, low, medium, high, critical or other.",
    snippet: "priority: ",
  },
  {
    key: "response_action",
    type: "response action ID",
    required: false,
    description: "Response action the task runs.",
    snippet: "response_action: ",
  },
  {
    key: "args",
    type: "mapping",
    required: false,
    description: "Static arguments for the response action.",
    snippet: "args:\n  ",
  },
]

/** What the cursor is on, for completing values in the case type YAML. */
export type CaseTypeYamlSlot =
  | { kind: "key"; from: number }
  | { kind: "task_key"; from: number }
  | { kind: "fields" | "tables" | "response_action" | "priority"; from: number }

const VALUE_SLOT = /^\s*(?:-\s+)?(response_action|priority):\s*([\w-]*)$/
const FLOW_LIST_SLOT = /^(fields|tables):\s*\[(?:[^\]]*,)?\s*(\w*)$/
const ITEM_SLOT = /^(\s*)(-\s+)?(\w*)$/
const TOP_KEY_SLOT = /^(\w*)$/
const KEY_LINE = /^(\s*)(?:-\s+)?(\w+):/
const ITEM_LINE = /^(\s*)-\s/

function indentOf(line: string): number {
  return line.length - line.trimStart().length
}

/** The key holding the list item that a line at `indent` belongs to. */
function listKey(
  previous: readonly string[],
  indent: number,
  isItem: boolean
): string | null {
  let index = previous.length - 1
  let itemIndent = indent
  if (!isItem) {
    for (; index >= 0; index--) {
      const item = ITEM_LINE.exec(previous[index])
      if (item && item[1].length < indent) {
        itemIndent = item[1].length
        break
      }
      if (previous[index].trim() && indentOf(previous[index]) < indent) {
        return null
      }
    }
  }
  for (; index >= 0; index--) {
    const key = KEY_LINE.exec(previous[index])
    if (key && key[1].length < itemIndent) {
      return key[2]
    }
  }
  return null
}

/**
 * Find what can be completed at `pos`: a top-level key, a task key, a field
 * ID, a table name, a response action ID or a priority. `from` is where the
 * word being typed starts. Returns `null` anywhere else.
 */
export function caseTypeYamlSlot(
  text: string,
  pos: number,
  root?: "task_groups" | "tasks"
): CaseTypeYamlSlot | null {
  const lineStart = text.lastIndexOf("\n", pos - 1) + 1
  const before = text.slice(lineStart, pos)
  const value = VALUE_SLOT.exec(before)
  if (value) {
    const kind = value[1] === "priority" ? "priority" : "response_action"
    return { kind, from: pos - value[2].length }
  }
  const flow = FLOW_LIST_SLOT.exec(before)
  if (flow) {
    const kind = flow[1] === "fields" ? "fields" : "tables"
    return { kind, from: pos - flow[2].length }
  }
  if (TOP_KEY_SLOT.test(before)) {
    if (root === undefined) {
      return { kind: "key", from: lineStart }
    }
    return root === "tasks" ? { kind: "task_key", from: lineStart } : null
  }
  const item = ITEM_SLOT.exec(before)
  if (!item) {
    return null
  }
  const isItem = item[2] !== undefined
  const from = pos - item[3].length
  const parent = listKey(
    text.slice(0, lineStart).split("\n"),
    item[1].length,
    isItem
  )
  if (isItem && (parent === "fields" || parent === "tables")) {
    return { kind: parent, from }
  }
  if (parent === "tasks") {
    return { kind: "task_key", from }
  }
  if (parent === null && root === "tasks") {
    return { kind: "task_key", from }
  }
  return null
}
