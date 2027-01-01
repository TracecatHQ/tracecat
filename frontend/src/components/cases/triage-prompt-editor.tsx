"use client"

import { completionStatus } from "@codemirror/autocomplete"
import type { EditorView } from "@codemirror/view"
import { useId, useRef, useState } from "react"
import type { CaseTriageSettingsRead, PromptExpressionRead } from "@/client"
import { ExpressionTextArea } from "@/components/editor/expression-input"
import {
  SettingsCard,
  SettingsSection,
} from "@/components/settings/settings-layout"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { getApiErrorDetail } from "@/lib/errors"
import { cn } from "@/lib/utils"

/** Longest prompt the API stores. */
export const MAX_PROMPT_CHARS = 8_000

const NO_EXPRESSIONS: PromptExpressionRead[] = []

/** Props for {@link TriagePromptEditor}. */
export interface TriagePromptEditorProps {
  settings: CaseTriageSettingsRead
  /** Saves the prompt; null goes back to the default. Rejects on failure. */
  onSave: (template: string | null) => Promise<unknown>
}

/**
 * Edits the message each triage run opens with. Like other settings it saves
 * on blur and Escape discards the edit, but a refused prompt stays in the
 * editor so nothing typed is lost.
 */
export function TriagePromptEditor({
  settings,
  onSave,
}: TriagePromptEditorProps) {
  const defaultTemplate = settings.default_prompt_template ?? ""
  const custom = settings.prompt_template ?? null
  const saved = custom ?? defaultTemplate
  const [draft, setDraft] = useState<string>()
  const [error, setError] = useState<string>()
  const [pending, setPending] = useState(false)
  const [resetOpen, setResetOpen] = useState(false)
  const viewRef = useRef<EditorView | null>(null)
  const visited = useRef(false)
  const countId = useId()
  const errorId = useId()

  const value = draft ?? saved
  // Code points, which is how the API counts.
  const length = [...value].length
  const tooLong = length > MAX_PROMPT_CHARS
  const edited = draft !== undefined && draft !== saved
  const expressions = settings.prompt_expressions ?? NO_EXPRESSIONS

  async function save(template: string | null) {
    setPending(true)
    try {
      await onSave(template)
      setDraft(undefined)
      setError(undefined)
    } catch (cause) {
      setError(getApiErrorDetail(cause) ?? "Could not save the prompt.")
    } finally {
      setPending(false)
    }
  }

  function commit() {
    if (pending || draft === undefined) {
      return
    }
    if (!edited) {
      setDraft(undefined)
      setError(undefined)
      return
    }
    if (tooLong) {
      setError(
        `The prompt is longer than ${MAX_PROMPT_CHARS.toLocaleString("en-US")} characters.`
      )
      return
    }
    void save(draft === defaultTemplate ? null : draft)
  }

  function discard() {
    const view = viewRef.current
    // The editor holds back a new value for a second after typing, so put the
    // saved text in directly.
    view?.dispatch({
      changes: { from: 0, to: view.state.doc.length, insert: saved },
      selection: { anchor: saved.length },
    })
    setDraft(undefined)
    setError(undefined)
  }

  function insert(expression: string) {
    const view = viewRef.current
    if (!view || pending) {
      return
    }
    // Before the first visit the caret sits at the start, which nobody chose.
    const { from, to } = visited.current
      ? view.state.selection.main
      : { from: view.state.doc.length, to: view.state.doc.length }
    view.focus()
    view.dispatch({
      changes: { from, to, insert: expression },
      selection: { anchor: from + expression.length },
      scrollIntoView: true,
      userEvent: "input",
    })
  }

  let status = custom === null ? "Default prompt" : "Custom prompt"
  if (pending) {
    status = "Saving"
  } else if (edited) {
    status = "Not saved"
  }

  return (
    <SettingsSection
      title="Prompt"
      description="The message each triage run opens with. It saves when you leave the editor; Escape discards your edit."
      action={
        <Button
          variant="outline"
          size="sm"
          disabled={pending || (custom === null && draft === undefined)}
          // Keeps focus in the editor, so the edit is not saved first.
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => {
            if (custom === null) {
              discard()
            } else {
              setResetOpen(true)
            }
          }}
        >
          Reset to default
        </Button>
      }
    >
      <SettingsCard>
        <div className="space-y-2 p-4">
          <div
            onFocus={() => {
              visited.current = true
            }}
            onBlur={commit}
            onKeyDownCapture={(event) => {
              const view = viewRef.current
              // An open completion list takes the Escape instead.
              if (
                event.key === "Escape" &&
                !event.nativeEvent.isComposing &&
                view &&
                completionStatus(view.state) !== "active"
              ) {
                discard()
              }
            }}
          >
            <ExpressionTextArea
              value={value}
              disabled={pending}
              expressions={expressions}
              placeholder="Type @ to add an expression..."
              ariaLabel="Triage prompt"
              ariaDescribedBy={error ? `${countId} ${errorId}` : countId}
              ariaInvalid={Boolean(error) || tooLong}
              onCreateEditor={(view) => {
                viewRef.current = view
              }}
              onChange={(next) => {
                setDraft(next)
                setError(undefined)
              }}
            />
          </div>
          <div
            id={countId}
            className="flex justify-between gap-4 text-xs text-muted-foreground"
          >
            <span>{status}</span>
            <span
              className={cn(
                "tabular-nums",
                tooLong && "text-red-600 dark:text-red-400"
              )}
            >
              {length.toLocaleString("en-US")} /{" "}
              {MAX_PROMPT_CHARS.toLocaleString("en-US")}
            </span>
          </div>
          {error ? (
            <p
              id={errorId}
              role="alert"
              className="whitespace-pre-line break-words text-xs text-red-600 dark:text-red-400"
            >
              {error}
            </p>
          ) : null}
          <p className="text-xs text-muted-foreground">
            The safety rules and the answer format are fixed and cannot be
            edited here. Analyst hypotheses are added at the end if the prompt
            leaves them out.
          </p>
        </div>
        <ExpressionGroup
          title="Case details"
          expressions={expressions.filter(({ untrusted }) => !untrusted)}
          onInsert={insert}
        />
        <ExpressionGroup
          title="Case data, always wrapped as untrusted data"
          expressions={expressions.filter(({ untrusted }) => untrusted)}
          onInsert={insert}
        />
      </SettingsCard>
      <AlertDialog open={resetOpen} onOpenChange={setResetOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Reset to the default prompt?</AlertDialogTitle>
            <AlertDialogDescription>
              Your custom prompt is deleted. New triage runs use the default.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void save(null)}>
              Reset
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </SettingsSection>
  )
}

function ExpressionGroup({
  title,
  expressions,
  onInsert,
}: {
  title: string
  expressions: PromptExpressionRead[]
  onInsert: (expression: string) => void
}) {
  if (expressions.length === 0) {
    return null
  }
  return (
    <div className="space-y-2 p-4 text-xs">
      <h4 className="font-medium">{title}</h4>
      <ul aria-label={title} className="space-y-1.5">
        {expressions.map(({ expression, name, description }) => (
          <li
            key={name}
            className="grid grid-cols-[152px_minmax(0,1fr)] items-baseline gap-3"
          >
            <button
              type="button"
              aria-label={`Insert ${name}`}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => onInsert(expression)}
              className="w-fit max-w-full break-all rounded-sm border bg-background px-1.5 py-0.5 text-left font-mono text-[11px] hover:bg-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            >
              {name}
            </button>
            <span className="text-muted-foreground">{description}</span>
          </li>
        ))}
      </ul>
    </div>
  )
}
