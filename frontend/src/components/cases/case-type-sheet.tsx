"use client"

import { type Diagnostic, lintGutter, setDiagnostics } from "@codemirror/lint"
import type { Extension } from "@codemirror/state"
import { EditorView } from "@codemirror/view"
import { CheckIcon, Loader2, TriangleAlertIcon } from "lucide-react"
import { useEffect, useMemo, useState } from "react"
import {
  type ApiError,
  type CaseTypeProblem,
  caseTypesCreateCaseTypePreview,
} from "@/client"
import { CaseTypeBadge } from "@/components/cases/case-type-badge"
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
import { toast } from "@/components/ui/use-toast"
import { useCaseType, useCaseTypeMutations } from "@/hooks/use-case-types"
import { useDebounce } from "@/hooks/use-debounce"
import {
  CASE_TYPE_YAML_TEMPLATE,
  caseTypeToYaml,
  caseTypeYamlRange,
  parseCaseTypeYaml,
} from "@/lib/case-type-yaml"
import { getApiErrorDetail } from "@/lib/errors"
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
}

/** Side panel that creates a case type from YAML, or edits one when `editRef` is set. */
export function CaseTypeSheet({
  open,
  onOpenChange,
  editRef,
}: CaseTypeSheetProps) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        side="right"
        className="flex w-full flex-col gap-0 p-0 sm:max-w-3xl"
      >
        <SheetHeader className="space-y-1 border-b px-4 py-3 pr-12 text-left">
          <SheetTitle className="text-base">
            {editRef ? "Edit case type" : "Create case type"}
          </SheetTitle>
          <SheetDescription className="text-xs">
            {editRef
              ? "Changes to fields, tables, or tasks save a new version. Existing cases keep theirs."
              : "Describe the fields, tables, and tasks a case of this type has."}
          </SheetDescription>
        </SheetHeader>
        {open && (
          <CaseTypeLoader
            editRef={editRef}
            onDone={() => onOpenChange(false)}
          />
        )}
      </SheetContent>
    </Sheet>
  )
}

function CaseTypeLoader({
  editRef,
  onDone,
}: {
  editRef?: string
  onDone: () => void
}) {
  const workspaceId = useWorkspaceId()
  const { caseType, caseTypeIsLoading, caseTypeError } = useCaseType(
    workspaceId,
    editRef ?? null
  )
  if (editRef === undefined) {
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
  if (caseTypeIsLoading || !caseType) {
    return <CenteredSpinner />
  }
  return (
    <CaseTypeYamlEditor
      initialText={caseTypeToYaml(caseType)}
      editRef={editRef}
      onDone={onDone}
    />
  )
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
  const [extensions] = useState<Extension[]>(() => [
    tracecatSyntaxHighlighting,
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
  ])

  const parsed = useMemo(
    () => parseCaseTypeYaml(text, editRef),
    [text, editRef]
  )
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

  function revealProblem(problem: Diagnostic) {
    if (!view) {
      return
    }
    const from = Math.min(problem.from, view.state.doc.length)
    view.dispatch({
      selection: { anchor: from },
      effects: EditorView.scrollIntoView(from, { y: "center" }),
    })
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
      <div className="min-h-0 flex-1 overflow-hidden">
        <CodeEditor
          value={text}
          onChange={setText}
          language="yaml"
          extensions={extensions}
          onCreateEditor={setView}
          className="h-full rounded-none [&_.cm-editor]:h-full [&_.cm-editor]:rounded-none [&_.cm-editor]:border-0 [&_.cm-scroller]:rounded-none"
        />
      </div>
      <div className="flex h-11 flex-none items-center justify-between gap-3 border-t px-3 text-xs text-muted-foreground">
        <div className="flex min-w-0 items-center gap-3">
          <CaseTypeYamlStatus
            isChecking={isChecking}
            problems={diagnostics}
            onSelect={revealProblem}
          />
          <span className="hidden flex-none tabular-nums sm:inline">
            Ln {cursor.line}, Col {cursor.column}
          </span>
          <span className="hidden flex-none sm:inline">YAML</span>
          {parsed.draft && (
            <CaseTypeBadge
              caseType={parsed.draft}
              className="max-w-24 sm:max-w-[12rem]"
            />
          )}
        </div>
        <Button size="sm" disabled={!canSave} onClick={() => void save()}>
          {isEdit ? "Save" : "Create"}
        </Button>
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
