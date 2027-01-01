"use client"

import {
  autocompletion,
  type Completion,
  type CompletionContext,
  type CompletionResult,
  closeCompletion,
  completionStatus,
} from "@codemirror/autocomplete"
import { syntaxTree } from "@codemirror/language"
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

const PLACEHOLDER = formatEntities([
  {
    type: "resource_uid",
    value: KNOWLEDGE_ENTITY_TYPES.resource_uid.placeholder,
  },
])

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

/** Writes a whole entity and leaves the cursor in its empty value. */
const WHOLE_ENTITIES = typeCompletions((type) => (view, _, from, to) => {
  const before = view.state.sliceDoc(from - 1, from) === "{" ? from - 1 : from
  const after = view.state.sliceDoc(to, to + 1) === "}" ? to + 1 : to
  const entity = `{"type": "${type}", "value": ""}`
  const { doc } = view.state
  const rest = doc.sliceString(0, before) + doc.sliceString(after)
  const insert = rest.trim() === "" ? `[\n  ${entity}\n]` : entity
  const end = before + insert.lastIndexOf('""') + 1
  view.dispatch({
    changes: { from: before, to: after, insert },
    selection: { anchor: end },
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

/** Completes the 20 types, inside `"type": ""` or as a whole new entity. */
export function completeEntityTypes(
  context: CompletionContext
): CompletionResult | null {
  const { state, pos } = context
  const node = syntaxTree(state).resolveInner(pos, -1)
  if (node.name === "String" && node.parent?.name === "Property") {
    const key = node.parent.getChild("PropertyName")
    if (!key || state.sliceDoc(key.from, key.to) !== '"type"') {
      return null
    }
    const from = node.from + 1
    return matching(TYPE_NAMES, from, state.sliceDoc(from, pos))
  }
  // A bare word is never valid here, so it can only be a type being looked up.
  const start = /(^|[[,{])\s*(\w*)$/.exec(state.sliceDoc(0, pos))
  if (!start) {
    return null
  }
  const [, opener, typed] = start
  let parent: typeof node | null = node
  while (parent && parent.name !== "Object" && parent.name !== "Array") {
    parent = parent.parent
  }
  if (opener !== "{" && parent?.name === "Object") {
    return null
  }
  return opener === "{" || typed !== "" || context.explicit
    ? matching(WHOLE_ENTITIES, pos - typed.length, typed)
    : null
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

/** The values an entry matches on, as a JSON list of `{type, value}`. */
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
    const { length } = view.state.doc
    view.dispatch(
      setDiagnostics(
        view.state,
        shown.map(({ from, to, message }) => ({
          from: Math.min(from, length),
          to: Math.min(to, length),
          severity: "error",
          message,
        }))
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
          {shown.map(({ index, line, message }) => (
            <li key={`${index}:${message}`} className="flex gap-2">
              <span className="shrink-0 font-medium tabular-nums">
                {index === null
                  ? `Line ${line}`
                  : `Entity ${index + 1}, line ${line}`}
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
