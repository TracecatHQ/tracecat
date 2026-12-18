"use client"

import {
  type CompletionContext,
  closeCompletion,
  completionStatus,
} from "@codemirror/autocomplete"
import { type Diagnostic, lintGutter, setDiagnostics } from "@codemirror/lint"
import { EditorState, type Extension } from "@codemirror/state"
import { EditorView } from "@codemirror/view"
import {
  CheckIcon,
  CodeIcon,
  ListIcon,
  Loader2,
  TriangleAlertIcon,
} from "lucide-react"
import { useEffect, useMemo, useRef, useState } from "react"
import {
  ApiError,
  type CaseTypeDefinition_Input,
  type CaseTypeProblem,
  caseTypesCreateCaseTypePreview,
  type ValidationError,
} from "@/client"
import { CaseTypeBadge } from "@/components/cases/case-type-badge"
import {
  type CompletionOptions,
  completeCaseType,
  responseActionHover,
  responseActionTitles,
} from "@/components/cases/case-type-completion"
import { CaseTypeForm } from "@/components/cases/case-type-form"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { type ToggleTabOption, ToggleTabs } from "@/components/ui/toggle-tabs"
import { toast } from "@/components/ui/use-toast"
import {
  useCaseType,
  useCaseTypeMutations,
  useCaseTypes,
} from "@/hooks/use-case-types"
import { useDebounce } from "@/hooks/use-debounce"
import { useAllResponseActions } from "@/hooks/use-response-actions"
import {
  CASE_TYPE_YAML_TEMPLATE,
  type CaseTypeDraft,
  caseTypeDraftToYaml,
  caseTypeToYaml,
  caseTypeYamlRange,
  duplicateCaseTypeYaml,
  parseCaseTypeYaml,
  readCaseTypeYamlDraft,
} from "@/lib/case-type-yaml"
import { getApiErrorDetail } from "@/lib/errors"
import { useCaseFields, useListTables } from "@/lib/hooks"
import { useQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

const CHECK_DEBOUNCE_MS = 400

const EDITOR_THEME = EditorView.theme({
  "&": { height: "100%" },
  ".cm-diagnostic-error": {
    borderBottom: "2px wavy hsl(var(--destructive))",
  },
  ".cm-lint-marker-error": {
    backgroundImage: "none",
    backgroundColor: "hsl(var(--destructive))",
    borderRadius: "50%",
    width: "0.6em",
    height: "0.6em",
  },
  ".cm-tooltip.cm-tooltip-lint": {
    backgroundColor: "hsl(var(--popover))",
    color: "hsl(var(--popover-foreground))",
    border: "1px solid hsl(var(--border))",
    borderRadius: "6px",
    padding: "4px",
    maxWidth: "360px",
    boxShadow: "0 4px 6px -1px rgb(0 0 0 / 0.1)",
  },
  ".cm-tooltip-lint .cm-diagnostic": {
    padding: "4px 8px",
    borderLeft: "none",
    fontSize: "12px",
    whiteSpace: "pre-wrap",
  },
})

interface CaseTypeSheetProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Ref of the case type to edit. Omit to create a new one. */
  editRef?: string
  /** Ref of a case type to copy into a new one. */
  duplicateRef?: string
}

/** Let Escape dismiss an open autocomplete instead of closing the dialog. */
function closeEditorCompletion(event: KeyboardEvent) {
  const editor =
    event.target instanceof Element ? event.target.closest(".cm-editor") : null
  const view =
    editor instanceof HTMLElement ? EditorView.findFromDOM(editor) : null
  if (view && completionStatus(view.state) !== null) {
    event.preventDefault()
    closeCompletion(view)
  }
}

function sheetCopy(editRef?: string, duplicateRef?: string) {
  if (editRef) {
    return { title: "Edit case type" }
  }
  if (duplicateRef) {
    return { title: "Duplicate case type" }
  }
  return { title: "Create case type" }
}

/**
 * Dialog that creates a case type from YAML, edits one when `editRef` is
 * set, or starts a new one from a copy when `duplicateRef` is set.
 */
export function CaseTypeSheet({
  open,
  onOpenChange,
  editRef,
  duplicateRef,
}: CaseTypeSheetProps) {
  const copy = sheetCopy(editRef, duplicateRef)
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        size="xl"
        aria-describedby={undefined}
        onEscapeKeyDown={closeEditorCompletion}
        className="sm:max-w-4xl"
      >
        <DialogHeader>
          <DialogTitle>{copy.title}</DialogTitle>
        </DialogHeader>
        {/* The form and the YAML editor scroll themselves and pin their own
            status bar, so they take the place of DialogBody and DialogFooter. */}
        {open && (
          <CaseTypeLoader
            editRef={editRef}
            duplicateRef={duplicateRef}
            onDone={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}

function CaseTypeLoader({
  editRef,
  duplicateRef,
  onDone,
}: {
  editRef?: string
  duplicateRef?: string
  onDone: () => void
}) {
  const workspaceId = useWorkspaceId()
  const { responseActions } = useAllResponseActions(workspaceId)
  const actionTitles = useMemo(
    () => responseActionTitles(responseActions),
    [responseActions]
  )
  const sourceRef = editRef ?? duplicateRef ?? null
  const { caseType, caseTypeIsLoading, caseTypeError } = useCaseType(
    workspaceId,
    sourceRef
  )
  const { caseTypes, caseTypesIsLoading } = useCaseTypes(
    workspaceId,
    duplicateRef !== undefined
  )
  if (sourceRef === null) {
    return (
      <CaseTypeYamlEditor
        initialText={CASE_TYPE_YAML_TEMPLATE}
        onDone={onDone}
      />
    )
  }
  if (caseTypeError) {
    return (
      <div className="p-4">
        <AlertNotification
          level="error"
          message={`Error loading case type: ${caseTypeError.message}`}
        />
      </div>
    )
  }
  if (caseTypeIsLoading || !caseType || (duplicateRef && caseTypesIsLoading)) {
    return <CenteredSpinner />
  }
  if (editRef === undefined) {
    const taken = new Set((caseTypes ?? []).map((item) => item.ref))
    return (
      <CaseTypeYamlEditor
        initialText={duplicateCaseTypeYaml(caseType, taken, actionTitles)}
        onDone={onDone}
      />
    )
  }
  return (
    <CaseTypeYamlEditor
      initialText={caseTypeToYaml(caseType, actionTitles)}
      editRef={editRef}
      onDone={onDone}
    />
  )
}

type LocatedError = Pick<ValidationError, "msg" | "loc">

function isLocationSegment(value: unknown): value is string | number {
  return typeof value === "string" || typeof value === "number"
}

function isLocatedError(item: unknown): item is LocatedError {
  return (
    typeof item === "object" &&
    item !== null &&
    "msg" in item &&
    typeof item.msg === "string" &&
    "loc" in item &&
    Array.isArray(item.loc) &&
    item.loc.every(isLocationSegment)
  )
}

/** Server problems from a 422: each pydantic error located by its `loc`. */
export function problemsFromError(error: unknown): CaseTypeProblem[] | null {
  if (
    error instanceof ApiError &&
    typeof error.body === "object" &&
    error.body !== null &&
    "detail" in error.body &&
    Array.isArray(error.body.detail)
  ) {
    const located = error.body.detail.filter(isLocatedError).map((item) => {
      const start = item.loc.indexOf("definition")
      return {
        message: item.msg,
        path: start < 0 ? [] : item.loc.slice(start + 1),
      }
    })
    if (located.length > 0) {
      return located
    }
  }
  const message = getApiErrorDetail(error)
  if (message === null) {
    return null
  }
  return message.split("\n").map((line) => ({ message: line, path: [] }))
}

function CaseTypeYamlEditor({
  initialText,
  editRef,
  onDone,
}: {
  initialText: string
  editRef?: string
  onDone: () => void
}) {
  const workspaceId = useWorkspaceId()
  const isEdit = editRef !== undefined
  const { createCaseType, updateCaseType } = useCaseTypeMutations(workspaceId)
  const [text, setText] = useState(initialText)
  const [view, setView] = useState<EditorView | null>(null)
  const [cursor, setCursor] = useState({ line: 1, column: 1 })
  const [mode, setMode] = useState<"form" | "yaml">("form")
  const [isFormValid, setIsFormValid] = useState(true)
  const [pendingProblem, setPendingProblem] = useState<Diagnostic | null>(null)
  const { caseFields } = useCaseFields(workspaceId)
  const { tables } = useListTables({ workspaceId })
  const { responseActions } = useAllResponseActions(workspaceId)
  const options = useMemo<CompletionOptions>(
    () => ({
      fields: (caseFields ?? []).filter((field) => !field.reserved),
      tables: tables ?? [],
      responseActions,
    }),
    [caseFields, tables, responseActions]
  )
  // The editor's extensions are created once, so completions read the
  // latest workspace data through a ref.
  const optionsRef = useRef(options)
  optionsRef.current = options
  const actionTitles = useMemo(
    () => responseActionTitles(options.responseActions),
    [options.responseActions]
  )
  const [extensions] = useState<Extension[]>(() => {
    // CodeMirror tracks a completion source by identity, so it must stay the
    // same function across transactions.
    const languageData = [
      {
        autocomplete: (context: CompletionContext) =>
          completeCaseType(context, optionsRef.current),
      },
    ]
    return [
      tracecatSyntaxHighlighting,
      responseActionHover(() => optionsRef.current.responseActions),
      EditorState.languageData.of(() => languageData),
      lintGutter(),
      EDITOR_THEME,
      EditorView.updateListener.of((update) => {
        if (!update.selectionSet && !update.docChanged) {
          return
        }
        const head = update.state.selection.main.head
        const line = update.state.doc.lineAt(head)
        setCursor({ line: line.number, column: head - line.from + 1 })
      }),
    ]
  })

  const parsed = useMemo(
    () => parseCaseTypeYaml(text, editRef),
    [text, editRef]
  )
  const rawDraft = useMemo(() => readCaseTypeYamlDraft(text), [text])

  useEffect(() => {
    if (mode === "form" && rawDraft === null) {
      setMode("yaml")
    }
  }, [mode, rawDraft])

  const currentDefinition = parsed.draft?.definition ?? null
  const definitionKey = currentDefinition
    ? JSON.stringify(currentDefinition)
    : ""
  // Keep one object identity per serialized definition so editing top-level
  // metadata (name, description, icon) does not reset the preview debounce.
  const [latestCheck, setLatestCheck] = useState<{
    key: string
    definition: CaseTypeDefinition_Input | null
  }>({ key: definitionKey, definition: currentDefinition })
  if (latestCheck.key !== definitionKey) {
    setLatestCheck({
      key: definitionKey,
      definition: currentDefinition,
    })
  }
  const [settledCheck] = useDebounce(latestCheck, CHECK_DEBOUNCE_MS)
  const settledKey = settledCheck.key
  const settledDefinition = settledCheck.definition

  // The server checks what the text cannot: expressions, and whether the
  // fields, tables and response actions exist.
  const check = useQuery<CaseTypeProblem[], ApiError>({
    queryKey: ["case-type-check", workspaceId, settledKey],
    queryFn: async () => {
      if (settledDefinition === null) {
        return []
      }
      try {
        const preview = await caseTypesCreateCaseTypePreview({
          workspaceId,
          requestBody: { definition: settledDefinition },
        })
        return preview.problems
      } catch (error) {
        const problems = problemsFromError(error)
        if (problems === null) {
          throw error
        }
        return problems
      }
    },
    enabled: settledDefinition !== null,
    retry: false,
    staleTime: 0,
  })
  const isChecking =
    definitionKey !== "" && (definitionKey !== settledKey || check.isFetching)
  const serverProblems = useMemo<CaseTypeProblem[]>(() => {
    if (definitionKey === "" || isChecking) {
      return []
    }
    if (check.error) {
      return [
        {
          message: "The definition could not be checked. Try again.",
          path: [],
        },
      ]
    }
    return check.data ?? []
  }, [definitionKey, isChecking, check.error, check.data])

  const diagnostics = useMemo<Diagnostic[]>(
    () => [
      ...parsed.problems,
      ...serverProblems.map((problem) => ({
        ...caseTypeYamlRange(text, problem.path),
        severity: "error" as const,
        message: problem.message,
      })),
    ],
    [parsed.problems, serverProblems, text]
  )

  // Mark every problem in the text: underline, gutter dot and hover card.
  useEffect(() => {
    if (!view) {
      return
    }
    const length = view.state.doc.length
    view.dispatch(
      setDiagnostics(
        view.state,
        diagnostics.map((problem) => {
          let from = Math.min(problem.from, length)
          let to = Math.max(from, Math.min(problem.to, length))
          // An empty range (e.g. a syntax error at the end) has nothing to
          // underline or hover, so cover the character beside it.
          if (to === from) {
            if (to < length) {
              to += 1
            } else {
              from = Math.max(0, from - 1)
            }
          }
          return { ...problem, from, to }
        })
      )
    )
  }, [view, diagnostics])

  useEffect(() => {
    if (mode !== "yaml" || !view || !pendingProblem) {
      return
    }
    const from = Math.min(pendingProblem.from, view.state.doc.length)
    view.dispatch({
      selection: { anchor: from },
      effects: EditorView.scrollIntoView(from, { y: "center" }),
    })
    view.focus()
    setPendingProblem(null)
  }, [mode, view, pendingProblem])

  const isPending = createCaseType.isPending || updateCaseType.isPending
  const hasFormError = mode === "form" && !isFormValid
  const canSave =
    parsed.draft !== null &&
    !isChecking &&
    diagnostics.length === 0 &&
    !hasFormError &&
    !isPending

  async function save() {
    const draft = parsed.draft
    if (!canSave || draft === null) {
      return
    }
    const { ref, ...body } = draft
    try {
      if (isEdit) {
        await updateCaseType.mutateAsync({ ref, requestBody: body })
      } else {
        await createCaseType.mutateAsync(draft)
      }
      toast({ title: isEdit ? "Case type saved" : "Case type created" })
      onDone()
    } catch (error) {
      toast({
        title: isEdit ? "Error saving case type" : "Error creating case type",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    }
  }

  return (
    <>
      <div className="flex min-h-0 flex-1">
        {mode === "form" && rawDraft && (
          <CaseTypeForm
            draft={rawDraft}
            onChange={(draft: CaseTypeDraft) =>
              setText(caseTypeDraftToYaml(draft, actionTitles))
            }
            onValidChange={setIsFormValid}
            isEdit={isEdit}
            fields={options.fields}
            tables={options.tables}
            responseActions={options.responseActions}
          />
        )}
        <div
          className={`min-h-0 min-w-0 flex-1 overflow-hidden ${mode === "yaml" ? "" : "hidden"}`}
        >
          <CodeEditor
            value={text}
            onChange={setText}
            language="yaml"
            extensions={extensions}
            onCreateEditor={setView}
            className="h-full rounded-none [&_.cm-editor]:h-full [&_.cm-editor]:rounded-none [&_.cm-editor]:border-0 [&_.cm-scroller]:rounded-none"
          />
        </div>
      </div>
      <div className="flex h-11 flex-none items-center justify-between gap-3 border-t px-3 text-xs text-muted-foreground">
        <div className="flex min-w-0 items-center gap-3">
          <ToggleTabs
            options={
              [
                {
                  value: "form",
                  content: (
                    <div className="flex items-center gap-1">
                      <ListIcon className="size-3" />
                      <span className="text-xs">Form</span>
                    </div>
                  ),
                  tooltip:
                    rawDraft === null
                      ? "Fix the YAML errors to use the form"
                      : "Use form fields",
                  ariaLabel: "Form mode",
                  disabled: rawDraft === null,
                },
                {
                  value: "yaml",
                  content: (
                    <div className="flex items-center gap-1">
                      <CodeIcon className="size-3" />
                      <span className="text-xs">YAML</span>
                    </div>
                  ),
                  tooltip: "Use YAML editor",
                  ariaLabel: "YAML mode",
                },
              ] satisfies ToggleTabOption<"form" | "yaml">[]
            }
            value={mode}
            onValueChange={setMode}
            size="sm"
            className="w-auto flex-none"
          />
          <CaseTypeYamlStatus
            isChecking={isChecking}
            hasFormError={hasFormError}
            problems={diagnostics}
            onSelect={(problem) => {
              setPendingProblem(problem)
              setMode("yaml")
            }}
          />
          {mode === "yaml" && (
            <>
              <span className="hidden flex-none tabular-nums sm:inline">
                Ln {cursor.line}, Col {cursor.column}
              </span>
              <span className="hidden flex-none sm:inline">YAML</span>
            </>
          )}
          {parsed.draft && (
            <span className="hidden min-w-0 sm:inline-flex">
              <CaseTypeBadge
                caseType={parsed.draft}
                className="max-w-24 sm:max-w-[12rem]"
              />
            </span>
          )}
        </div>
        <div className="flex flex-none items-center gap-2">
          <Button size="sm" disabled={!canSave} onClick={() => void save()}>
            {isEdit ? "Save" : "Create"}
          </Button>
        </div>
      </div>
    </>
  )
}

function CaseTypeYamlStatus({
  isChecking,
  hasFormError = false,
  problems,
  onSelect,
}: {
  isChecking: boolean
  hasFormError?: boolean
  problems: Diagnostic[]
  onSelect: (problem: Diagnostic) => void
}) {
  if (problems.length > 0) {
    const label =
      problems.length === 1 ? "1 problem" : `${problems.length} problems`
    return (
      <HoverCard openDelay={100} closeDelay={150}>
        <HoverCardTrigger asChild>
          <button
            type="button"
            className="flex flex-none items-center gap-1.5 rounded-sm text-destructive hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            onClick={() => problems[0] && onSelect(problems[0])}
          >
            <TriangleAlertIcon className="size-3.5" />
            {label}
          </button>
        </HoverCardTrigger>
        <HoverCardContent
          side="top"
          align="start"
          className="w-96 max-w-[calc(100vw-2rem)] p-1"
        >
          <ul aria-label="Problems" className="max-h-64 overflow-auto">
            {problems.map((problem, index) => (
              <li key={`${index}-${problem.message}`}>
                <button
                  type="button"
                  className="flex w-full gap-2 rounded-sm px-2 py-1.5 text-left text-xs hover:bg-muted"
                  onClick={() => onSelect(problem)}
                >
                  <TriangleAlertIcon className="mt-0.5 size-3 flex-none text-destructive" />
                  <span className="min-w-0 break-words">{problem.message}</span>
                </button>
              </li>
            ))}
          </ul>
        </HoverCardContent>
      </HoverCard>
    )
  }
  if (hasFormError) {
    return (
      <span className="flex flex-none items-center gap-1.5 text-destructive">
        <TriangleAlertIcon className="size-3.5" />
        Invalid task YAML
      </span>
    )
  }
  if (isChecking) {
    return (
      <span className="flex flex-none items-center gap-1.5">
        <Loader2 className="size-3.5 animate-spin" />
        Checking
      </span>
    )
  }
  return (
    <span className="flex flex-none items-center gap-1.5">
      <CheckIcon className="size-3.5" />
      Valid
    </span>
  )
}
