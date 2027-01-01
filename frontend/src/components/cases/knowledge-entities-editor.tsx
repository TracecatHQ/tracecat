"use client"

import {
  autocompletion,
  type Completion,
  type CompletionContext,
  type CompletionResult,
  closeCompletion,
  completionStatus,
} from "@codemirror/autocomplete"
import { jsonLanguage } from "@codemirror/lang-json"
import { lintGutter, setDiagnostics } from "@codemirror/lint"
import type { Extension } from "@codemirror/state"
import { EditorView } from "@codemirror/view"
import { useEffect, useState } from "react"
import type { KnowledgeEntityType } from "@/client"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import {
  KNOWLEDGE_ENTITY_GROUPS,
  KNOWLEDGE_ENTITY_TYPES,
} from "@/lib/knowledge"
import { type EntityProblem, formatEntities } from "@/lib/knowledge-entities"
import { isKeyOf } from "@/lib/triage"

const PLACEHOLDER = formatEntities(
  (["resource_uid", "subnet"] as const).map((type) => ({
    type,
    value: KNOWLEDGE_ENTITY_TYPES[type].placeholder,
  }))
)

const TYPES: KnowledgeEntityType[] = Object.keys(KNOWLEDGE_ENTITY_TYPES).filter(
  (type) => isKeyOf(KNOWLEDGE_ENTITY_TYPES, type)
)

function typeCompletions(
  apply: (type: KnowledgeEntityType) => Completion["apply"]
): Completion[] {
  return TYPES.map((type) => {
    const { label, detail, group, placeholder } = KNOWLEDGE_ENTITY_TYPES[type]
    const name = detail ? `${label} (${detail})` : label
    return {
      label: type,
      detail: name,
      info: `Example: ${placeholder}`,
      section: { name: group, rank: KNOWLEDGE_ENTITY_GROUPS.indexOf(group) },
      apply: apply(type),
    }
  })
}

const TYPE_NAMES = typeCompletions((type) => type)

/** Turns the line into an entity and leaves the cursor in its empty value. */
const WHOLE_ENTITIES = typeCompletions((type) => (view, _, from) => {
  const line = view.state.doc.lineAt(from)
  const insert = `{"type": "${type}", "value": ""}`
  view.dispatch({
    changes: { from: line.from, to: line.to, insert },
    selection: { anchor: line.from + insert.length - 2 },
    userEvent: "input.complete",
  })
})

/** Those whose type or plain name holds the typed text, in picker order. */
function matching(
  options: readonly Completion[],
  from: number,
  typed: string
): CompletionResult | null {
  const query = typed.toLowerCase()
  const found = options.filter(({ label, detail }) =>
    `${label} ${detail}`.toLowerCase().includes(query)
  )
  return found.length > 0 ? { from, options: found, filter: false } : null
}

/** Completes the 20 types, inside `"type": ""` or as a whole line. */
export function completeEntityTypes(
  context: CompletionContext
): CompletionResult | null {
  const { state, pos } = context
  const line = state.doc.lineAt(pos)
  const before = line.text.slice(0, pos - line.from)
  const after = line.text.slice(pos - line.from)

  const start = /^\s*(\{?)\s*([\w ]*)$/.exec(before)
  if (start) {
    const [, brace, typed] = start
    const isNewEntity = /^\s*\}?\s*$/.test(after)
    return isNewEntity && (brace || typed || context.explicit)
      ? matching(WHOLE_ENTITIES, pos - typed.length, typed)
      : null
  }

  // Parsed on its own, so a broken line above cannot hide this one.
  const node = jsonLanguage.parser
    .parse(line.text)
    .resolveInner(pos - line.from, -1)
  const key = node.parent?.getChild("PropertyName")
  if (
    node.name !== "String" ||
    !key ||
    line.text.slice(key.from, key.to) !== '"type"'
  ) {
    return null
  }
  const from = line.from + node.from + 1
  return matching(TYPE_NAMES, from, state.sliceDoc(from, pos))
}

/**
 * Close the completion list an Escape was pressed in. A dialog sees the key
 * before the editor does and would close along with it.
 */
export function closeCompletionOnEscape(event: KeyboardEvent): boolean {
  const view =
    event.target instanceof HTMLElement
      ? EditorView.findFromDOM(event.target)
      : null
  return (
    view !== null &&
    completionStatus(view.state) === "active" &&
    closeCompletion(view)
  )
}

const EXTENSIONS: Extension[] = [
  tracecatSyntaxHighlighting,
  lintGutter(),
  autocompletion({ override: [completeEntityTypes], icons: false }),
  EditorView.contentAttributes.of({ "aria-label": "Entities" }),
]

/** Props for {@link KnowledgeEntitiesEditor}. */
export interface KnowledgeEntitiesEditorProps {
  value: string
  onChange: (value: string) => void
  /** What is wrong in the text, marked in the gutter and listed below it. */
  problems: readonly EntityProblem[]
}

/** The values an entry matches on, as one `{type, value}` JSON object per line. */
export function KnowledgeEntitiesEditor({
  value,
  onChange,
  problems,
}: KnowledgeEntitiesEditorProps) {
  const [view, setView] = useState<EditorView | null>(null)
  const shown = useSettled(problems, view)

  useEffect(() => {
    if (!view) {
      return
    }
    const { doc } = view.state
    view.dispatch(
      setDiagnostics(
        view.state,
        shown
          .filter(({ line }) => line <= doc.lines)
          .map(({ line, message }) => {
            const { from, to } = doc.line(line)
            return { from, to, severity: "error", message }
          })
      )
    )
  }, [view, shown])

  return (
    <>
      <CodeEditor
        value={value}
        onChange={onChange}
        language="json"
        wrapLongLines
        indentWithTab={false}
        placeholder={PLACEHOLDER}
        extensions={EXTENSIONS}
        onCreateEditor={setView}
        className="[&_.cm-editor]:min-h-[140px] [&_.cm-scroller]:max-h-[320px]"
      />
      {shown.length > 0 ? (
        <ul
          role="alert"
          aria-label="Problems in entities"
          className="flex flex-col gap-1 text-xs text-red-600 dark:text-red-400"
        >
          {shown.map(({ line, message }) => (
            <li key={line} className="flex gap-2">
              <span className="shrink-0 font-medium tabular-nums">
                Line {line}
              </span>
              <span className="min-w-0 break-words">{message}</span>
            </li>
          ))}
        </ul>
      ) : null}
    </>
  )
}

/**
 * Half-typed JSON is never valid, so wait for a pause, and for an open
 * completion list to close, before saying so.
 */
function useSettled(
  problems: readonly EntityProblem[],
  view: EditorView | null
): readonly EntityProblem[] {
  const [settled, setSettled] = useState(problems)
  useEffect(() => {
    if (problems.length === 0) {
      setSettled(problems)
      return
    }
    const timer = setInterval(() => {
      if (!view || completionStatus(view.state) === null) {
        setSettled(problems)
        clearInterval(timer)
      }
    }, 400)
    return () => clearInterval(timer)
  }, [problems, view])
  return settled
}
