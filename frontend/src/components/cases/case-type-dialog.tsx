"use client"

import { Plus, Trash2Icon } from "lucide-react"
import { type FormEvent, useEffect, useState } from "react"
import type {
  CasePriority,
  CaseTypeDefinition_Input,
  CaseTypeTask,
} from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import { useCaseType, useCaseTypeMutations } from "@/hooks/use-case-types"
import { useAllResponseActions } from "@/hooks/use-response-actions"
import { getApiErrorDetail } from "@/lib/errors"
import { useCaseFields, useListTables } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

const FORM_ID = "case-type-form"
const REF_PATTERN = /^[a-z][a-z0-9_]{0,63}$/
const NO_RESPONSE_ACTION = "__none__"
const PRIORITY_VALUES = Object.keys(PRIORITIES) as CasePriority[]

interface TaskGroupDraft {
  title: string
  tasks: CaseTypeTask[]
}

interface CaseTypeDraft {
  ref: string
  name: string
  description: string
  fields: string[]
  tables: string[]
  taskGroups: TaskGroupDraft[]
  tasks: CaseTypeTask[]
}

const EMPTY_DRAFT: CaseTypeDraft = {
  ref: "",
  name: "",
  description: "",
  fields: [],
  tables: [],
  taskGroups: [],
  tasks: [],
}

function toDefinition(draft: CaseTypeDraft): CaseTypeDefinition_Input {
  return {
    fields: draft.fields,
    tables: draft.tables,
    task_groups: draft.taskGroups,
    tasks: draft.tasks,
  }
}

interface CaseTypeDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Ref of the case type to edit. Omit to create a new one. */
  editRef?: string
}

/** Dialog that creates a case type, or edits one when `editRef` is set. */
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
              : "Choose the fields, tables, and tasks a case of this type has."}
          </DialogDescription>
        </DialogHeader>
        {open && (
          <CaseTypeForm editRef={editRef} onDone={() => onOpenChange(false)} />
        )}
      </DialogContent>
    </Dialog>
  )
}

function CaseTypeForm({
  editRef,
  onDone,
}: {
  editRef?: string
  onDone: () => void
}) {
  const workspaceId = useWorkspaceId()
  const isEdit = editRef !== undefined
  const { caseType, caseTypeIsLoading, caseTypeError } = useCaseType(
    workspaceId,
    editRef ?? null
  )
  const { caseFields } = useCaseFields(workspaceId)
  const { tables } = useListTables({ workspaceId })
  const { responseActions } = useAllResponseActions(workspaceId)
  const { createCaseType, updateCaseType } = useCaseTypeMutations(workspaceId)
  const [draft, setDraft] = useState<CaseTypeDraft>(EMPTY_DRAFT)
  const [loadedRef, setLoadedRef] = useState<string | null>(null)

  useEffect(() => {
    if (!caseType || loadedRef === caseType.ref) {
      return
    }
    setLoadedRef(caseType.ref)
    setDraft({
      ref: caseType.ref,
      name: caseType.name,
      description: caseType.description ?? "",
      fields: caseType.definition.fields ?? [],
      tables: caseType.definition.tables ?? [],
      taskGroups: (caseType.definition.task_groups ?? []).map((group) => ({
        title: group.title,
        tasks: group.tasks ?? [],
      })),
      tasks: caseType.definition.tasks ?? [],
    })
  }, [caseType, loadedRef])

  if (isEdit && caseTypeError) {
    return (
      <DialogBody>
        <AlertNotification
          level="error"
          message={`Error loading case type: ${caseTypeError.message}`}
        />
      </DialogBody>
    )
  }
  if (isEdit && (caseTypeIsLoading || loadedRef === null)) {
    return (
      <DialogBody>
        <CenteredSpinner />
      </DialogBody>
    )
  }

  const update = (patch: Partial<CaseTypeDraft>) =>
    setDraft((current) => ({ ...current, ...patch }))
  const refInvalid = !isEdit && draft.ref !== "" && !REF_PATTERN.test(draft.ref)
  const isPending = createCaseType.isPending || updateCaseType.isPending
  const canSubmit =
    draft.name.trim() !== "" && draft.ref !== "" && !refInvalid && !isPending

  // Fields and tables the type names that no longer exist stay listed so they
  // can be unchecked.
  const fieldOptions = [
    ...new Set([
      ...(caseFields ?? [])
        .filter((field) => !field.reserved)
        .map((field) => field.id),
      ...draft.fields,
    ]),
  ]
  const tableOptions = [
    ...new Set([...(tables ?? []).map((table) => table.name), ...draft.tables]),
  ]

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const description = draft.description.trim() || null
    try {
      if (isEdit) {
        await updateCaseType.mutateAsync({
          ref: draft.ref,
          requestBody: {
            name: draft.name.trim(),
            description,
            definition: toDefinition(draft),
          },
        })
      } else {
        await createCaseType.mutateAsync({
          ref: draft.ref,
          name: draft.name.trim(),
          description,
          definition: toDefinition(draft),
        })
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
        <form id={FORM_ID} onSubmit={handleSubmit} className="space-y-6">
          <div className="grid grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor="case-type-name">Name</Label>
              <Input
                id="case-type-name"
                value={draft.name}
                placeholder="Phishing"
                onChange={(event) => update({ name: event.target.value })}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="case-type-ref">Reference</Label>
              <Input
                id="case-type-ref"
                value={draft.ref}
                placeholder="phishing"
                disabled={isEdit}
                aria-invalid={refInvalid}
                onChange={(event) => update({ ref: event.target.value })}
              />
              <p className="text-xs text-muted-foreground">
                {refInvalid
                  ? "Use lowercase letters, digits, and underscores, starting with a letter."
                  : "Used to create cases of this type. It cannot change later."}
              </p>
            </div>
          </div>
          <div className="space-y-2">
            <Label htmlFor="case-type-description">Description</Label>
            <Textarea
              id="case-type-description"
              value={draft.description}
              rows={2}
              onChange={(event) => update({ description: event.target.value })}
            />
          </div>
          <div className="grid grid-cols-2 gap-4">
            <NameChecklist
              label="Fields"
              emptyText="No custom fields in this workspace."
              options={fieldOptions}
              selected={draft.fields}
              onChange={(fields) => update({ fields })}
            />
            <NameChecklist
              label="Tables"
              emptyText="No tables in this workspace."
              options={tableOptions}
              selected={draft.tables}
              onChange={(tables) => update({ tables })}
            />
          </div>
          <div className="space-y-3">
            <div className="space-y-1">
              <Label>Tasks</Label>
              <p className="text-xs text-muted-foreground">
                Titles accept {"${{ case.fields.<field> }}"}. Descriptions also
                accept {"${{ case.tables.<table> }}"}.
              </p>
            </div>
            {draft.taskGroups.map((group, groupIndex) => (
              <div key={groupIndex} className="space-y-3 rounded-md border p-3">
                <div className="flex items-center gap-2">
                  <Input
                    aria-label="Group title"
                    value={group.title}
                    placeholder="Group title"
                    onChange={(event) =>
                      update({
                        taskGroups: replaceAt(draft.taskGroups, groupIndex, {
                          ...group,
                          title: event.target.value,
                        }),
                      })
                    }
                  />
                  <RemoveButton
                    label="Remove group"
                    onClick={() =>
                      update({
                        taskGroups: removeAt(draft.taskGroups, groupIndex),
                      })
                    }
                  />
                </div>
                <TaskList
                  tasks={group.tasks}
                  responseActions={responseActions}
                  onChange={(tasks) =>
                    update({
                      taskGroups: replaceAt(draft.taskGroups, groupIndex, {
                        ...group,
                        tasks,
                      }),
                    })
                  }
                />
              </div>
            ))}
            <TaskList
              tasks={draft.tasks}
              responseActions={responseActions}
              onChange={(tasks) => update({ tasks })}
              extraAction={
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7"
                  onClick={() =>
                    update({
                      taskGroups: [
                        ...draft.taskGroups,
                        { title: "", tasks: [] },
                      ],
                    })
                  }
                >
                  <Plus className="mr-1 size-3.5" />
                  Add group
                </Button>
              }
            />
          </div>
        </form>
      </DialogBody>
      <DialogFooter>
        <Button size="sm" type="submit" form={FORM_ID} disabled={!canSubmit}>
          {isEdit ? "Save" : "Create"}
        </Button>
      </DialogFooter>
    </>
  )
}

function replaceAt<T>(items: T[], index: number, item: T): T[] {
  return items.map((current, i) => (i === index ? item : current))
}

function removeAt<T>(items: T[], index: number): T[] {
  return items.filter((_, i) => i !== index)
}

function RemoveButton({
  label,
  onClick,
}: {
  label: string
  onClick: () => void
}) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className="size-7 shrink-0 text-muted-foreground"
      aria-label={label}
      onClick={onClick}
    >
      <Trash2Icon className="size-3.5" />
    </Button>
  )
}

function NameChecklist({
  label,
  emptyText,
  options,
  selected,
  onChange,
}: {
  label: string
  emptyText: string
  options: string[]
  selected: string[]
  onChange: (selected: string[]) => void
}) {
  return (
    <div className="space-y-2">
      <Label>{label}</Label>
      <div className="max-h-40 space-y-2 overflow-y-auto rounded-md border p-3">
        {options.length === 0 && (
          <p className="text-xs text-muted-foreground">{emptyText}</p>
        )}
        {options.map((option) => {
          const id = `case-type-${label}-${option}`
          return (
            <div key={option} className="flex items-center gap-2">
              <Checkbox
                id={id}
                checked={selected.includes(option)}
                onCheckedChange={(checked) =>
                  onChange(
                    checked === true
                      ? [...selected, option]
                      : selected.filter((name) => name !== option)
                  )
                }
              />
              <label htmlFor={id} className="truncate font-mono text-xs">
                {option}
              </label>
            </div>
          )
        })}
      </div>
    </div>
  )
}

function TaskList({
  tasks,
  responseActions,
  onChange,
  extraAction,
}: {
  tasks: CaseTypeTask[]
  responseActions: { id: string; title: string }[]
  onChange: (tasks: CaseTypeTask[]) => void
  extraAction?: React.ReactNode
}) {
  return (
    <div className="space-y-3">
      {tasks.map((task, index) => {
        const patch = (changes: Partial<CaseTypeTask>) =>
          onChange(replaceAt(tasks, index, { ...task, ...changes }))
        return (
          <div key={index} className="space-y-2 rounded-md border p-3">
            <div className="flex items-center gap-2">
              <Input
                aria-label="Task title"
                value={task.title}
                placeholder="Task title"
                onChange={(event) => patch({ title: event.target.value })}
              />
              <RemoveButton
                label="Remove task"
                onClick={() => onChange(removeAt(tasks, index))}
              />
            </div>
            <Textarea
              aria-label="Task description"
              value={task.description ?? ""}
              placeholder="Description"
              rows={2}
              onChange={(event) =>
                patch({ description: event.target.value || null })
              }
            />
            <div className="grid grid-cols-2 gap-2">
              <Select
                value={task.priority ?? "unknown"}
                onValueChange={(value) =>
                  patch({ priority: value as CasePriority })
                }
              >
                <SelectTrigger aria-label="Priority" className="h-8 text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {PRIORITY_VALUES.map((priority) => (
                    <SelectItem key={priority} value={priority}>
                      {PRIORITIES[priority].label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Select
                value={task.response_action ?? NO_RESPONSE_ACTION}
                onValueChange={(value) =>
                  patch(
                    value === NO_RESPONSE_ACTION
                      ? { response_action: null, args: null }
                      : { response_action: value }
                  )
                }
              >
                <SelectTrigger
                  aria-label="Response action"
                  className="h-8 text-xs"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NO_RESPONSE_ACTION}>
                    No response action
                  </SelectItem>
                  {responseActions.map((action) => (
                    <SelectItem key={action.id} value={action.id}>
                      {action.title}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
        )
      })}
      <div className="flex items-center gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-7"
          onClick={() => onChange([...tasks, { title: "" }])}
        >
          <Plus className="mr-1 size-3.5" />
          Add task
        </Button>
        {extraAction}
      </div>
    </div>
  )
}
