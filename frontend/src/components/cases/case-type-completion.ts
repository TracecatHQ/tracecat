import type {
  Completion,
  CompletionContext,
  CompletionResult,
} from "@codemirror/autocomplete"
import type { Extension } from "@codemirror/state"
import { EditorView, hoverTooltip } from "@codemirror/view"
import type {
  CaseFieldReadMinimal,
  CasePriority,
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
export const PRIORITIES: readonly CasePriority[] = $CasePriority.enum

/**
 * Build a lookup from response action refs and IDs to their display titles.
 */
export function responseActionTitles(
  actions: readonly ResponseActionRead[]
): Map<string, string> {
  return new Map(
    actions.flatMap((action) => [
      [action.id, action.title],
      [action.ref, action.title],
    ])
  )
}

/**
 * Locate a response action ref or UUID on a YAML line when the offset is inside it.
 */
export function responseActionIdAt(
  lineText: string,
  offset: number
): { id: string; from: number; to: number } | null {
  const match =
    /^(\s*(?:-\s+)?response_action:\s*)([0-9a-fA-F-]{36}|[a-z][a-z0-9_]{0,63})(?![\w-])/.exec(
      lineText
    )
  if (!match) {
    return null
  }
  const from = match[1].length
  const to = from + match[2].length
  if (offset < from || offset >= to) {
    return null
  }
  return { id: match[2], from, to }
}

function singleLineTitle(title: string): string {
  return title.replace(/[\r\n]+/g, " ")
}

/**
 * Return a line-scoped replacement for inserting a response action and title.
 */
export function responseActionCompletionChange(
  text: string,
  from: number,
  action: Pick<ResponseActionRead, "ref" | "title">
): { from: number; to: number; insert: string } {
  const lineEnd = text.indexOf("\n", from)
  return {
    from,
    to: lineEnd < 0 ? text.length : lineEnd,
    insert: `${action.ref} # ${singleLineTitle(action.title)}`,
  }
}

const RESPONSE_ACTION_HOVER_THEME = EditorView.theme({
  ".cm-tooltip.cm-tooltip-hover:has(.cm-response-action-tooltip)": {
    backgroundColor: "hsl(var(--popover))",
    color: "hsl(var(--popover-foreground))",
    border: "1px solid hsl(var(--border))",
    borderRadius: "6px",
    padding: "4px",
    boxShadow: "none",
  },
})

/**
 * Show response action titles and descriptions when hovering over YAML refs.
 */
export function responseActionHover(
  getActions: () => ResponseActionRead[]
): Extension {
  return [
    RESPONSE_ACTION_HOVER_THEME,
    hoverTooltip(
      (view, pos, side) => {
        const line = view.state.doc.lineAt(pos)
        const offset = pos - line.from - (side > 0 ? 1 : 0)
        const match = responseActionIdAt(line.text, offset)
        if (!match) {
          return null
        }
        const action = getActions().find(
          ({ id, ref }) => ref === match.id || id === match.id
        )
        if (!action) {
          return null
        }
        return {
          pos: line.from + match.from,
          end: line.from + match.to,
          create() {
            const dom = document.createElement("div")
            dom.className = "cm-response-action-tooltip max-w-[360px] px-2 py-1"
            const title = document.createElement("div")
            title.className = "text-xs font-medium"
            title.textContent = action.title
            dom.appendChild(title)
            if (action.description) {
              const description = document.createElement("div")
              description.className = "text-xs text-muted-foreground"
              description.textContent = action.description
              dom.appendChild(description)
            }
            return { dom }
          },
        }
      },
      { hideOnChange: true }
    ),
  ]
}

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
        detail: action.ref,
        info: action.description || undefined,
        apply: (view, _completion, from) => {
          const change = responseActionCompletionChange(
            view.state.doc.toString(),
            from,
            action
          )
          view.dispatch({
            changes: change,
            selection: { anchor: change.from + change.insert.length },
          })
        },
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
