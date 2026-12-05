"use client"

import type {
  Completion,
  CompletionContext,
  CompletionResult,
} from "@codemirror/autocomplete"
import { type Diagnostic, lintGutter, setDiagnostics } from "@codemirror/lint"
import { EditorState, type Extension } from "@codemirror/state"
import { EditorView } from "@codemirror/view"
import {
  CheckIcon,
  Loader2,
  PanelRightIcon,
  TriangleAlertIcon,
} from "lucide-react"
import { useEffect, useMemo, useRef, useState } from "react"
import {
  $CasePriority,
  type ApiError,
  type CaseFieldReadMinimal,
  type CaseTypeProblem,
  caseTypesCreateCaseTypePreview,
  type ResponseActionRead,
  type TableReadMinimal,
} from "@/client"
import { CaseTypeBadge } from "@/components/cases/case-type-badge"
import { CaseTypeForm } from "@/components/cases/case-type-form"
import { CaseTypeSchemaPane } from "@/components/cases/case-type-schema-pane"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Button } from "@/components/ui/button"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import {
  useCaseType,
  useCaseTypeMutations,
  useCaseTypes,
} from "@/hooks/use-case-types"
import { useDebounce } from "@/hooks/use-debounce"
import { useAllResponseActions } from "@/hooks/use-response-actions"
import {
  CASE_TYPE_SCHEMA_KEYS,
  CASE_TYPE_SCHEMA_TASK_KEYS,
  CASE_TYPE_YAML_TEMPLATE,
  type CaseTypeDraft,
  type CaseTypeSchemaKey,
  caseTypeDraftToYaml,
  caseTypeToYaml,
  caseTypeYamlRange,
  caseTypeYamlSlot,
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

function sheetCopy(editRef?: string, duplicateRef?: string) {
  if (editRef) {
    return {
      title: "Edit case type",
      description:
        "Changes to fields, tables, or tasks save a new version. Existing cases keep theirs.",
    }
  }
  if (duplicateRef) {
    return {
      title: "Duplicate case type",
      description: `A new case type copied from ${duplicateRef}. Change anything before creating it.`,
    }
  }
  return {
    title: "Create case type",
    description:
      "Describe the fields, tables, and tasks a case of this type has.",
  }
}

/**
 * Side panel that creates a case type from YAML, edits one when `editRef` is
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
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        side="right"
        className="flex w-full flex-col gap-0 p-0 sm:max-w-3xl lg:max-w-5xl"
      >
        <SheetHeader className="space-y-1 border-b px-4 py-3 pr-12 text-left">
          <SheetTitle className="text-base">{copy.title}</SheetTitle>
          <SheetDescription className="text-xs">
            {copy.description}
          </SheetDescription>
        </SheetHeader>
        {open && (
          <CaseTypeLoader
            editRef={editRef}
            duplicateRef={duplicateRef}
            onDone={() => onOpenChange(false)}
          />
        )}
      </SheetContent>
    </Sheet>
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
        initialText={duplicateCaseTypeYaml(caseType, taken)}
        onDone={onDone}
      />
    )
  }
  return (
    <CaseTypeYamlEditor
      initialText={caseTypeToYaml(caseType)}
      editRef={editRef}
      onDone={onDone}
    />
  )
}

interface CompletionOptions {
  fields: CaseFieldReadMinimal[]
  tables: TableReadMinimal[]
  responseActions: ResponseActionRead[]
}

const PRIORITIES: readonly string[] = $CasePriority.enum

function keyCompletions(keys: readonly CaseTypeSchemaKey[]): Completion[] {
  return keys.map((key) => ({
    label: key.key,
    detail: key.type,
    info: key.description,
    apply: key.snippet,
    type: "property",
  }))
}

/** Complete keys, fields, tables, response actions and priorities. */
function completeCaseType(
  context: CompletionContext,
  options: CompletionOptions
): CompletionResult | null {
  const slot = caseTypeYamlSlot(
    context.state.sliceDoc(0, context.pos),
    context.pos
  )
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
      completions = keyCompletions(CASE_TYPE_SCHEMA_KEYS)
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

interface LocatedError {
  msg: string
  loc: (string | number)[]
}

function isLocatedError(item: unknown): item is LocatedError {
  return (
    typeof item === "object" &&
    item !== null &&
    "msg" in item &&
    typeof item.msg === "string" &&
    "loc" in item &&
    Array.isArray(item.loc)
  )
}

/** Server problems from a 422: each pydantic error located by its `loc`. */
function problemsFromError(error: unknown): CaseTypeProblem[] | null {
  const body = (error as Partial<ApiError> | null)?.body as
    | { detail?: unknown }
    | undefined
  const detail = body?.detail
  if (Array.isArray(detail)) {
    const located = detail.filter(isLocatedError).map((item) => {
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
  const [showSchema, setShowSchema] = useState(true)
  const [mode, setMode] = useState<"form" | "yaml">("form")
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

  const definitionKey = parsed.draft
    ? JSON.stringify(parsed.draft.definition)
    : ""
  const [settledKey] = useDebounce(definitionKey, CHECK_DEBOUNCE_MS)

  // The server checks what the text cannot: expressions, and whether the
  // fields, tables and response actions exist.
  const check = useQuery<CaseTypeProblem[], ApiError>({
    queryKey: ["case-type-check", workspaceId, settledKey],
    queryFn: async () => {
      try {
        const preview = await caseTypesCreateCaseTypePreview({
          workspaceId,
          requestBody: { definition: JSON.parse(String(settledKey)) },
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
    enabled: settledKey !== "",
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

  function insert(snippet: string) {
    if (!view) {
      return
    }
    view.dispatch(view.state.replaceSelection(snippet))
    view.focus()
  }

  const isPending = createCaseType.isPending || updateCaseType.isPending
  const canSave =
    parsed.draft !== null &&
    !isChecking &&
    diagnostics.length === 0 &&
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
              setText(caseTypeDraftToYaml(draft))
            }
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
        {mode === "yaml" && showSchema && (
          <CaseTypeSchemaPane
            fields={options.fields}
            tables={options.tables}
            responseActions={options.responseActions}
            onInsert={insert}
            className="hidden w-72 flex-none lg:flex"
          />
        )}
      </div>
      <div className="flex h-11 flex-none items-center justify-between gap-3 border-t px-3 text-xs text-muted-foreground">
        <div className="flex min-w-0 items-center gap-3">
          <TooltipProvider delayDuration={300}>
            <Tabs
              value={mode}
              onValueChange={(value) => {
                if (value === "form" || value === "yaml") {
                  setMode(value)
                }
              }}
            >
              <TabsList className="h-7 rounded-md p-0.5">
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span
                      className="inline-flex"
                      tabIndex={rawDraft === null ? 0 : undefined}
                    >
                      <TabsTrigger
                        value="form"
                        disabled={rawDraft === null}
                        disableUnderline
                        className="h-6 px-2 py-0 text-xs"
                      >
                        Form
                      </TabsTrigger>
                    </span>
                  </TooltipTrigger>
                  {rawDraft === null && (
                    <TooltipContent>
                      Fix the YAML errors to use the form
                    </TooltipContent>
                  )}
                </Tooltip>
                <TabsTrigger
                  value="yaml"
                  disableUnderline
                  className="h-6 px-2 py-0 text-xs"
                >
                  YAML
                </TabsTrigger>
              </TabsList>
            </Tabs>
          </TooltipProvider>
          <CaseTypeYamlStatus
            isChecking={isChecking}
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
            <CaseTypeBadge
              caseType={parsed.draft}
              className="max-w-24 sm:max-w-[12rem]"
            />
          )}
        </div>
        <div className="flex flex-none items-center gap-2">
          {mode === "yaml" && (
            <Button
              variant="ghost"
              size="sm"
              className="hidden h-7 gap-1.5 px-2 text-xs lg:flex"
              aria-pressed={showSchema}
              onClick={() => setShowSchema((shown) => !shown)}
            >
              <PanelRightIcon className="size-3.5" />
              Schema
            </Button>
          )}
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
  problems,
  onSelect,
}: {
  isChecking: boolean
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
