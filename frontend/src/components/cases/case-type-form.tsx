"use client"

import { ArrowDownIcon, ArrowUpIcon, PlusIcon, Trash2Icon } from "lucide-react"
import type {
  CaseFieldReadMinimal,
  CasePriority,
  CaseTypeTask,
  CaseTypeTaskGroup_Input,
  ResponseActionRead,
  TableReadMinimal,
} from "@/client"
import { $CasePriority } from "@/client"
import { PRIORITIES } from "@/components/cases/case-categories"
import { CaseTypeIcon } from "@/components/cases/case-type-badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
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
import {
  CASE_TYPE_NAME_MAX_LENGTH,
  type CaseTypeDraft,
} from "@/lib/case-type-yaml"

const NO_RESPONSE_ACTION = "__none__"
const PRIORITIES_LIST: readonly CasePriority[] = $CasePriority.enum

/** Form editor for a parsed case type draft. */
export function CaseTypeForm({
  draft,
  onChange,
  isEdit,
  fields,
  tables,
  responseActions,
}: {
  draft: CaseTypeDraft
  onChange: (draft: CaseTypeDraft) => void
  isEdit: boolean
  fields: CaseFieldReadMinimal[]
  tables: TableReadMinimal[]
  responseActions: ResponseActionRead[]
}) {
  const selectedFields = draft.definition.fields ?? []
  const selectedTables = draft.definition.tables ?? []
  const availableFields = fields.filter((field) => !field.reserved)
  const fieldOptions = [
    ...availableFields,
    ...selectedFields
      .filter(
        (fieldId) => !availableFields.some((field) => field.id === fieldId)
      )
      .map((fieldId) => ({
        id: fieldId,
        display_name: fieldId,
      })),
  ]
  const tableOptions = [
    ...tables,
    ...selectedTables
      .filter((name) => !tables.some((table) => table.name === name))
      .map((name) => ({ name })),
  ]

  function update(patch: Partial<CaseTypeDraft>) {
    onChange({ ...draft, ...patch })
  }

  function updateDefinition(patch: Partial<CaseTypeDraft["definition"]>) {
    update({ definition: { ...draft.definition, ...patch } })
  }

  function updateGroup(index: number, group: CaseTypeTaskGroup_Input) {
    updateDefinition({
      task_groups: (draft.definition.task_groups ?? []).map((current, i) =>
        i === index ? group : current
      ),
    })
  }

  return (
    <div className="min-h-0 flex-1 overflow-y-auto p-4">
      <div className="mx-auto max-w-3xl space-y-6">
        <section className="space-y-3" aria-label="Case type details">
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="case-type-name">Name</Label>
              <Input
                id="case-type-name"
                value={draft.name}
                maxLength={CASE_TYPE_NAME_MAX_LENGTH}
                placeholder="Phishing"
                onChange={(event) => update({ name: event.target.value })}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="case-type-ref">Reference</Label>
              <Input
                id="case-type-ref"
                value={draft.ref}
                maxLength={64}
                disabled={isEdit}
                placeholder="phishing"
                onChange={(event) => update({ ref: event.target.value })}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="case-type-description">Description</Label>
            <Textarea
              id="case-type-description"
              value={draft.description ?? ""}
              rows={2}
              onChange={(event) =>
                update({ description: event.target.value || null })
              }
            />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="case-type-icon">Icon</Label>
              <div className="flex items-center gap-2">
                <Input
                  id="case-type-icon"
                  value={draft.icon ?? ""}
                  placeholder="lucide:shield-check"
                  onChange={(event) =>
                    update({ icon: event.target.value || null })
                  }
                />
                <span
                  className="flex size-9 flex-none items-center justify-center rounded-md border"
                  aria-label="Icon preview"
                >
                  <CaseTypeIcon caseType={draft} className="size-4" />
                </span>
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="case-type-icon-color">Icon color</Label>
              <div className="flex items-center gap-2">
                <Input
                  id="case-type-icon-color-picker"
                  aria-label="Icon color picker"
                  type="color"
                  className="h-9 w-11 shrink-0 p-1"
                  value={draft.icon_color ?? "#000000"}
                  onChange={(event) =>
                    update({ icon_color: event.target.value })
                  }
                />
                <Input
                  id="case-type-icon-color"
                  value={draft.icon_color ?? ""}
                  placeholder="#ef4444"
                  onChange={(event) =>
                    update({ icon_color: event.target.value || null })
                  }
                />
              </div>
            </div>
          </div>
        </section>

        <section className="grid gap-5 sm:grid-cols-2">
          <Checklist
            label="Fields"
            emptyText="No custom fields in this workspace."
            options={fieldOptions.map((field) => ({
              key: field.id,
              label: field.display_name,
              detail: field.id,
            }))}
            selected={selectedFields}
            onChange={(fields) => updateDefinition({ fields })}
          />
          <Checklist
            label="Tables"
            emptyText="No tables in this workspace."
            options={tableOptions.map((table) => ({
              key: table.name,
              label: table.name,
            }))}
            selected={selectedTables}
            onChange={(tables) => updateDefinition({ tables })}
          />
        </section>

        <section className="space-y-3" aria-label="Tasks">
          <div className="space-y-1">
            <h2 className="text-sm font-medium">Tasks</h2>
            <p className="text-xs text-muted-foreground">
              Task titles accept {"${{ case.fields.<field> }}"}. Descriptions
              also accept {"${{ case.tables.<table> }}"}.
            </p>
          </div>
          {(draft.definition.task_groups ?? []).map((group, groupIndex) => (
            <div key={groupIndex} className="rounded-md border">
              <div className="flex items-center gap-2 p-3">
                <Input
                  aria-label={`Task group ${groupIndex + 1} title`}
                  className="font-medium"
                  value={group.title}
                  placeholder="Group title"
                  onChange={(event) =>
                    updateGroup(groupIndex, {
                      ...group,
                      title: event.target.value,
                    })
                  }
                />
                <MoveButtons
                  label={`task group ${groupIndex + 1}`}
                  index={groupIndex}
                  count={(draft.definition.task_groups ?? []).length}
                  onMove={(offset) =>
                    updateDefinition({
                      task_groups: moveItem(
                        draft.definition.task_groups ?? [],
                        groupIndex,
                        offset
                      ),
                    })
                  }
                />
                <IconButton
                  label={`Remove task group ${groupIndex + 1}`}
                  onClick={() =>
                    updateDefinition({
                      task_groups: (draft.definition.task_groups ?? []).filter(
                        (_, index) => index !== groupIndex
                      ),
                    })
                  }
                />
              </div>
              <TaskList
                tasks={group.tasks ?? []}
                responseActions={responseActions}
                labelPrefix={`Group ${groupIndex + 1}`}
                onChange={(tasks) =>
                  updateGroup(groupIndex, { ...group, tasks })
                }
              />
            </div>
          ))}
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7"
            onClick={() =>
              updateDefinition({
                task_groups: [
                  ...(draft.definition.task_groups ?? []),
                  { title: "", tasks: [] },
                ],
              })
            }
          >
            <PlusIcon className="mr-1 size-3.5" />
            Add task group
          </Button>
          <div className="rounded-md border">
            <div className="px-3 py-2">
              <h3 className="text-sm font-medium">Ungrouped tasks</h3>
            </div>
            <TaskList
              tasks={draft.definition.tasks ?? []}
              responseActions={responseActions}
              labelPrefix="Ungrouped"
              onChange={(tasks) => updateDefinition({ tasks })}
            />
          </div>
        </section>
      </div>
    </div>
  )
}

function Checklist({
  label,
  emptyText,
  options,
  selected,
  onChange,
}: {
  label: string
  emptyText: string
  options: { key: string; label: string; detail?: string }[]
  selected: string[]
  onChange: (selected: string[]) => void
}) {
  const labelId = `case-type-${label.toLowerCase()}-label`
  return (
    <div className="space-y-2">
      <h2 id={labelId} className="text-sm font-medium">
        {label}
      </h2>
      <div
        className="max-h-40 space-y-2 overflow-y-auto rounded-md border p-3"
        aria-labelledby={labelId}
      >
        {options.length === 0 && (
          <p className="text-xs text-muted-foreground">{emptyText}</p>
        )}
        {options.map((option, index) => {
          const id = `case-type-${label.toLowerCase()}-${index}`
          return (
            <div key={option.key} className="flex items-center gap-2">
              <Checkbox
                id={id}
                checked={selected.includes(option.key)}
                onCheckedChange={(checked) =>
                  onChange(
                    checked === true
                      ? [...selected, option.key]
                      : selected.filter((value) => value !== option.key)
                  )
                }
              />
              <label
                htmlFor={id}
                className="flex min-w-0 items-baseline gap-1.5 text-xs"
              >
                <span className="truncate">{option.label}</span>
                {option.detail && option.detail !== option.label && (
                  <span className="truncate font-mono text-muted-foreground">
                    {option.detail}
                  </span>
                )}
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
  labelPrefix,
  onChange,
}: {
  tasks: CaseTypeTask[]
  responseActions: ResponseActionRead[]
  labelPrefix: string
  onChange: (tasks: CaseTypeTask[]) => void
}) {
  return (
    <>
      <div className="divide-y border-t px-3">
        {tasks.map((task, index) => {
          const taskNumber = index + 1
          function patchTask(changes: Partial<CaseTypeTask>) {
            onChange(
              tasks.map((current, taskIndex) =>
                taskIndex === index ? { ...task, ...changes } : current
              )
            )
          }
          return (
            <div
              key={index}
              className="space-y-2 py-3"
              aria-label={`${labelPrefix} task ${taskNumber}`}
            >
              <div className="flex items-center gap-2">
                <Input
                  aria-label={`${labelPrefix} task ${taskNumber} title`}
                  className="min-w-0 flex-1"
                  value={task.title}
                  placeholder="Task title"
                  onChange={(event) => patchTask({ title: event.target.value })}
                />
                <MoveButtons
                  label={`${labelPrefix} task ${taskNumber}`}
                  index={index}
                  count={tasks.length}
                  onMove={(offset) => onChange(moveItem(tasks, index, offset))}
                />
                <IconButton
                  label={`Remove ${labelPrefix.toLowerCase()} task ${taskNumber}`}
                  onClick={() =>
                    onChange(
                      tasks.filter((_, taskIndex) => taskIndex !== index)
                    )
                  }
                />
              </div>
              <div className="grid gap-2 sm:grid-cols-2">
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">
                    Priority
                  </Label>
                  <Select
                    value={task.priority ?? "unknown"}
                    onValueChange={(value) =>
                      patchTask({ priority: value as CasePriority })
                    }
                  >
                    <SelectTrigger
                      aria-label={`${labelPrefix} task ${taskNumber} priority`}
                      className="h-8 text-xs"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {PRIORITIES_LIST.map((priority) => (
                        <SelectItem key={priority} value={priority}>
                          {PRIORITIES[priority].label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">
                    Response action
                  </Label>
                  <Select
                    value={task.response_action ?? NO_RESPONSE_ACTION}
                    onValueChange={(value) =>
                      patchTask({
                        response_action:
                          value === NO_RESPONSE_ACTION ? null : value,
                      })
                    }
                  >
                    <SelectTrigger
                      aria-label={`${labelPrefix} task ${taskNumber} response action`}
                      className="h-8 text-xs"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NO_RESPONSE_ACTION}>None</SelectItem>
                      {responseActions.map((action) => (
                        <SelectItem key={action.id} value={action.id}>
                          {action.title}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </div>
              <Textarea
                aria-label={`${labelPrefix} task ${taskNumber} description`}
                value={task.description ?? ""}
                placeholder="Description"
                rows={2}
                onChange={(event) =>
                  patchTask({ description: event.target.value || null })
                }
              />
            </div>
          )
        })}
      </div>
      <div className="border-t px-3 py-2">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7"
          onClick={() => onChange([...tasks, { title: "" }])}
        >
          <PlusIcon className="mr-1 size-3.5" />
          Add task
        </Button>
      </div>
    </>
  )
}

function MoveButtons({
  label,
  index,
  count,
  onMove,
}: {
  label: string
  index: number
  count: number
  onMove: (offset: -1 | 1) => void
}) {
  return (
    <div className="flex shrink-0">
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-7"
        aria-label={`Move ${label} up`}
        disabled={index === 0}
        onClick={() => onMove(-1)}
      >
        <ArrowUpIcon className="size-3.5" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-7"
        aria-label={`Move ${label} down`}
        disabled={index === count - 1}
        onClick={() => onMove(1)}
      >
        <ArrowDownIcon className="size-3.5" />
      </Button>
    </div>
  )
}

function IconButton({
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

function moveItem<T>(items: T[], index: number, offset: -1 | 1): T[] {
  const next = [...items]
  const target = index + offset
  if (target < 0 || target >= next.length) {
    return next
  }
  const current = next[index]
  next[index] = next[target]
  next[target] = current
  return next
}
