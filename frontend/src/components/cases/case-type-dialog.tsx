"use client"

import { lintGutter, setDiagnostics } from "@codemirror/lint"
import type { Extension } from "@codemirror/state"
import type { EditorView } from "@codemirror/view"
import { CheckIcon, Loader2, TriangleAlertIcon } from "lucide-react"
import { useEffect, useMemo, useState } from "react"
import { type ApiError, caseTypesCreateCaseTypePreview } from "@/client"
import { CaseTypeBadge } from "@/components/cases/case-type-badge"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { toast } from "@/components/ui/use-toast"
import { useCaseType, useCaseTypeMutations } from "@/hooks/use-case-types"
import { useDebounce } from "@/hooks/use-debounce"
import {
  CASE_TYPE_YAML_TEMPLATE,
  caseTypeToYaml,
  parseCaseTypeYaml,
} from "@/lib/case-type-yaml"
import { getApiErrorDetail } from "@/lib/errors"
import { useQuery } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

const CHECK_DEBOUNCE_MS = 400

interface CaseTypeDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Ref of the case type to edit. Omit to create a new one. */
  editRef?: string
}

/** Dialog that creates a case type from YAML, or edits one when `editRef` is set. */
export function CaseTypeDialog({
  open,
  onOpenChange,
  editRef,
}: CaseTypeDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>
            {editRef ? "Edit case type" : "Create case type"}
          </DialogTitle>
          <DialogDescription>
            {editRef
              ? "Changes to fields, tables, or tasks save a new version. Existing cases keep theirs."
              : "Describe the fields, tables, and tasks a case of this type has."}
          </DialogDescription>
        </DialogHeader>
        {open && (
          <CaseTypeLoader
            editRef={editRef}
            onDone={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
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
      <CaseTypeYamlForm initialText={CASE_TYPE_YAML_TEMPLATE} onDone={onDone} />
    )
  }
  if (caseTypeError) {
    return (
      <DialogBody>
        <AlertNotification
          level="error"
          message={`Error loading case type: ${caseTypeError.message}`}
        />
      </DialogBody>
    )
  }
  if (caseTypeIsLoading || !caseType) {
    return (
      <DialogBody>
        <CenteredSpinner />
      </DialogBody>
    )
  }
  return (
    <CaseTypeYamlForm
      initialText={caseTypeToYaml(caseType)}
      editRef={editRef}
      onDone={onDone}
    />
  )
}

function CaseTypeYamlForm({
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
  const [extensions] = useState<Extension[]>(() => [
    tracecatSyntaxHighlighting,
    lintGutter(),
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
  const check = useQuery<string[], ApiError>({
    queryKey: ["case-type-check", workspaceId, settledKey],
    queryFn: async () => {
      try {
        const preview = await caseTypesCreateCaseTypePreview({
          workspaceId,
          requestBody: { definition: JSON.parse(String(settledKey)) },
        })
        return preview.problems
      } catch (error) {
        const detail = getApiErrorDetail(error)
        if (detail === null) {
          throw error
        }
        return detail.split("\n")
      }
    },
    enabled: settledKey !== "",
    retry: false,
    staleTime: 0,
  })
  const isChecking =
    definitionKey !== "" && (definitionKey !== settledKey || check.isFetching)
  let serverProblems: string[] = []
  if (definitionKey !== "" && !isChecking) {
    serverProblems = check.error
      ? ["The definition could not be checked. Try again."]
      : (check.data ?? [])
  }

  // Mark the problems in the text: underline, gutter and tooltip.
  useEffect(() => {
    if (!view) {
      return
    }
    const length = view.state.doc.length
    view.dispatch(
      setDiagnostics(
        view.state,
        parsed.problems.map((problem) => {
          const from = Math.min(problem.from, length)
          const to = Math.max(from, Math.min(problem.to, length))
          return { ...problem, from, to }
        })
      )
    )
  }, [view, parsed.problems])

  const problems = [
    ...parsed.problems.map((problem) => problem.message),
    ...serverProblems,
  ]
  const isPending = createCaseType.isPending || updateCaseType.isPending
  const canSave =
    parsed.draft !== null && !isChecking && problems.length === 0 && !isPending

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
      <DialogBody>
        <div className="space-y-3">
          <CodeEditor
            value={text}
            onChange={setText}
            language="yaml"
            wrapLongLines
            extensions={extensions}
            onCreateEditor={setView}
            className="[&_.cm-editor]:min-h-[320px]"
          />
          {problems.length > 0 && (
            <ul
              aria-label="Problems"
              className="space-y-1 text-xs text-destructive"
            >
              {problems.map((problem, index) => (
                <li key={`${index}-${problem}`} className="flex gap-1.5">
                  <TriangleAlertIcon className="mt-0.5 size-3 flex-none" />
                  <span className="min-w-0 break-words">{problem}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </DialogBody>
      <DialogFooter className="justify-between sm:justify-between">
        <div className="flex min-w-0 items-center gap-3 text-xs text-muted-foreground">
          <CaseTypeYamlStatus
            isChecking={isChecking}
            problemCount={problems.length}
          />
          {parsed.draft && <CaseTypeBadge caseType={parsed.draft} />}
        </div>
        <Button size="sm" disabled={!canSave} onClick={() => void save()}>
          {isEdit ? "Save" : "Create"}
        </Button>
      </DialogFooter>
    </>
  )
}

function CaseTypeYamlStatus({
  isChecking,
  problemCount,
}: {
  isChecking: boolean
  problemCount: number
}) {
  if (problemCount > 0) {
    return (
      <span className="flex flex-none items-center gap-1.5 text-destructive">
        <TriangleAlertIcon className="size-3.5" />
        {problemCount === 1 ? "1 problem" : `${problemCount} problems`}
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
