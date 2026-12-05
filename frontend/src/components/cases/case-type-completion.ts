import type {
  Completion,
  CompletionContext,
  CompletionResult,
} from "@codemirror/autocomplete"
import type {
  CaseFieldReadMinimal,
  ResponseActionRead,
  TableReadMinimal,
} from "@/client"
import { $CasePriority } from "@/client"
import {
  CASE_TYPE_SCHEMA_KEYS,
  CASE_TYPE_SCHEMA_TASK_KEYS,
  type CaseTypeSchemaKey,
  caseTypeYamlSlot,
  missingCaseTypeKeys,
} from "@/lib/case-type-yaml"

/** Workspace metadata available to case type YAML autocomplete. */
export interface CompletionOptions {
  fields: CaseFieldReadMinimal[]
  tables: TableReadMinimal[]
  responseActions: ResponseActionRead[]
}

/** Case priority values offered by YAML autocomplete. */
export const PRIORITIES: readonly string[] = $CasePriority.enum

/** Convert case type schema keys into CodeMirror completions. */
export function keyCompletions(
  keys: readonly CaseTypeSchemaKey[]
): Completion[] {
  return keys.map((key) => ({
    label: key.key,
    detail: key.required ? `${key.type}, required` : key.type,
    info: key.description,
    apply: key.snippet,
    type: "property",
  }))
}

/** Complete case type YAML keys and workspace values. */
export function completeCaseType(
  context: CompletionContext,
  options: CompletionOptions,
  root?: "task_groups" | "tasks"
): CompletionResult | null {
  const documentText = context.state.doc.toString()
  const slot = caseTypeYamlSlot(documentText, context.pos, root)
  if (slot === null) {
    return null
  }
  const typed = context.pos > slot.from
  let completions: Completion[]
  switch (slot.kind) {
    case "key":
      if (!typed && !context.explicit) {
        return null
      }
      completions = keyCompletions(
        missingCaseTypeKeys(documentText, CASE_TYPE_SCHEMA_KEYS)
      )
      break
    case "task_key":
      if (!typed && !context.explicit) {
        return null
      }
      completions = keyCompletions(CASE_TYPE_SCHEMA_TASK_KEYS)
      break
    case "fields":
      completions = options.fields.map((field) => ({
        label: field.id,
        detail: field.type,
        info: field.display_name || undefined,
        type: "variable",
      }))
      break
    case "tables":
      completions = options.tables.map((table) => ({
        label: table.name,
        type: "variable",
      }))
      break
    case "response_action":
      completions = options.responseActions.map((action) => ({
        label: action.title,
        detail: action.id.slice(0, 8),
        info: action.description || undefined,
        apply: action.id,
        type: "constant",
      }))
      break
    case "priority":
      completions = PRIORITIES.map((priority) => ({
        label: priority,
        type: "enum",
      }))
      break
  }
  return { from: slot.from, options: completions, validFor: /^[\w-]*$/ }
}
