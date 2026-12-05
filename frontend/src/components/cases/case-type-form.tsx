"use client"

import { ArrowDownIcon, ArrowUpIcon, PlusIcon, Trash2Icon } from "lucide-react"
import { type ReactNode, useId } from "react"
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
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto w-full max-w-2xl space-y-6 px-4 py-5 sm:px-6">
        <FormSection
          label="Name"
          description="Shown on cases and in the case types list. Up to 64 characters."
          htmlFor="case-type-name"
        >
          <Input
            id="case-type-name"
            className="h-8 text-xs"
            value={draft.name}
            maxLength={CASE_TYPE_NAME_MAX_LENGTH}
            placeholder="Phishing"
            onChange={(event) => update({ name: event.target.value })}
          />
        </FormSection>
        <FormSection
          label="Reference"
          description={
            isEdit
              ? "Used by workflows and the API. Cannot be changed after creation."
              : "Used by workflows and the API. Lowercase letters, numbers and underscores. Cannot be changed later."
          }
          htmlFor="case-type-ref"
        >
          <Input
            id="case-type-ref"
            className="h-8 text-xs"
            value={draft.ref}
            maxLength={64}
            disabled={isEdit}
            placeholder="phishing"
            onChange={(event) => update({ ref: event.target.value })}
          />
        </FormSection>
        <FormSection
          label="Description"
          description="Optional."
          htmlFor="case-type-description"
        >
          <Textarea
            id="case-type-description"
            className="text-xs"
            value={draft.description ?? ""}
            rows={2}
            onChange={(event) =>
              update({ description: event.target.value || null })
            }
          />
        </FormSection>
        <FormSection
          label="Icon"
          description="Optional Lucide icon, for example `lucide:shield-check`."
          htmlFor="case-type-icon"
        >
          <div className="flex items-center gap-2">
            <span
              className="flex size-8 flex-none items-center justify-center rounded-md border"
              aria-label="Icon preview"
            >
              <CaseTypeIcon caseType={draft} className="size-4" />
            </span>
            <Input
              id="case-type-icon"
              className="h-8 text-xs"
              value={draft.icon ?? ""}
              placeholder="lucide:shield-check"
              onChange={(event) => update({ icon: event.target.value || null })}
            />
          </div>
        </FormSection>
        <FormSection
          label="Icon color"
          description="Optional hex color for the icon, for example `#ef4444`."
          htmlFor="case-type-icon-color"
        >
          <div className="flex items-center gap-2">
            <Input
              id="case-type-icon-color-picker"
              aria-label="Icon color picker"
              type="color"
              className="h-8 w-10 p-1"
              value={draft.icon_color ?? "#000000"}
              onChange={(event) => update({ icon_color: event.target.value })}
            />
            <Input
              id="case-type-icon-color"
              className="h-8 text-xs"
              value={draft.icon_color ?? ""}
              placeholder="#ef4444"
              onChange={(event) =>
                update({ icon_color: event.target.value || null })
              }
            />
          </div>
        </FormSection>
        <FormSection
          label="Fields"
          description="Custom fields that cases of this type show and accept."
        >
          <Checklist
            idPrefix="fields"
            emptyText="No custom fields in this workspace."
            options={fieldOptions.map((field) => ({
              key: field.id,
              label: field.display_name,
              detail: field.id,
            }))}
            selected={selectedFields}
            onChange={(fields) => updateDefinition({ fields })}
          />
        </FormSection>
        <FormSection
          label="Tables"
          description="Tables linked to every case of this type."
        >
          <Checklist
            idPrefix="tables"
            emptyText="No tables in this workspace."
            options={tableOptions.map((table) => ({
              key: table.name,
              label: table.name,
            }))}
            selected={selectedTables}
            onChange={(tables) => updateDefinition({ tables })}
          />
        </FormSection>
        <FormSection
          label="Task groups"
          description="Groups of tasks created on every case of this type. Titles accept `${{ case.fields.<field> }}`; descriptions also accept `${{ case.tables.<table> }}`."
        >
          <div className="space-y-2">
            {(draft.definition.task_groups ?? []).map((group, groupIndex) => (
              <div key={groupIndex} className="rounded-md border">
                <div className="flex items-center gap-2 border-b p-2">
                  <Input
                    aria-label={`Task group ${groupIndex + 1} title`}
                    className="h-8 text-xs font-medium"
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
                        task_groups: (
                          draft.definition.task_groups ?? []
                        ).filter((_, index) => index !== groupIndex),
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
              className="h-8 w-full text-xs"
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
          </div>
        </FormSection>
        <FormSection
          label="Ungrouped tasks"
          description="Tasks created outside any group."
        >
          <div className="rounded-md border">
            <TaskList
              tasks={draft.definition.tasks ?? []}
              responseActions={responseActions}
              labelPrefix="Ungrouped"
              onChange={(tasks) => updateDefinition({ tasks })}
            />
          </div>
        </FormSection>
      </div>
    </div>
  )
}

function FormSection({
  label,
  description,
  htmlFor,
  children,
}: {
  label: string
  description: string
  htmlFor?: string
  children: ReactNode
}) {
  const labelId = useId()
  return (
    <section>
      <div className="flex flex-col gap-1">
        {htmlFor ? (
          <Label htmlFor={htmlFor} className="text-xs font-semibold">
            {label}
          </Label>
        ) : (
          <h2 id={labelId} className="text-xs font-semibold">
            {label}
          </h2>
        )}
        <p className="text-xs text-muted-foreground">
          {formatInlineCode(description)}
        </p>
      </div>
      <div className="mt-2" aria-labelledby={htmlFor ? undefined : labelId}>
        {children}
      </div>
    </section>
  )
}

function formatInlineCode(text: string): ReactNode[] {
  return text.split(/(`[^`]+`)/).map((part, index) =>
    part.startsWith("`") && part.endsWith("`") ? (
      <code
        key={index}
        className="rounded bg-muted px-1 py-0.5 font-mono tracking-tight"
      >
        {part.slice(1, -1)}
      </code>
    ) : (
      part
    )
  )
}

function Checklist({
  idPrefix,
  emptyText,
  options,
  selected,
  onChange,
}: {
  idPrefix: string
  emptyText: string
  options: { key: string; label: string; detail?: string }[]
  selected: string[]
  onChange: (selected: string[]) => void
}) {
  return (
    <div className="max-h-48 divide-y overflow-y-auto rounded-md border">
      {options.length === 0 && (
        <div className="px-3 py-2 text-xs text-muted-foreground">
          {emptyText}
        </div>
      )}
      {options.map((option, index) => {
        const id = `case-type-${idPrefix}-option-${index}`
        return (
          <div key={option.key} className="flex h-8 items-center gap-2 px-3">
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
              className="flex min-w-0 flex-1 items-center gap-2 text-xs"
            >
              <span className="min-w-0 truncate">{option.label}</span>
              {option.detail && option.detail !== option.label && (
                <span className="ml-auto truncate font-mono text-xs text-muted-foreground">
                  {option.detail}
                </span>
              )}
            </label>
          </div>
        )
      })}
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
      <div className="divide-y">
        {tasks.length === 0 ? (
          <div className="px-3 py-2 text-xs text-muted-foreground">
            No tasks yet.
          </div>
        ) : (
          tasks.map((task, index) => {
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
                className="space-y-2 p-2"
                aria-label={`${labelPrefix} task ${taskNumber}`}
              >
                <div className="flex items-center gap-2">
                  <Input
                    aria-label={`${labelPrefix} task ${taskNumber} title`}
                    className="h-8 min-w-0 flex-1 text-xs"
                    value={task.title}
                    placeholder="Task title"
                    onChange={(event) =>
                      patchTask({ title: event.target.value })
                    }
                  />
                  <MoveButtons
                    label={`${labelPrefix} task ${taskNumber}`}
                    index={index}
                    count={tasks.length}
                    onMove={(offset) =>
                      onChange(moveItem(tasks, index, offset))
                    }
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
                <div className="grid grid-cols-2 gap-2">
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
                <Textarea
                  aria-label={`${labelPrefix} task ${taskNumber} description`}
                  className="min-h-14 text-xs"
                  value={task.description ?? ""}
                  placeholder="Description (optional)"
                  rows={2}
                  onChange={(event) =>
                    patchTask({ description: event.target.value || null })
                  }
                />
              </div>
            )
          })
        )}
      </div>
      <div className="border-t p-1">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 text-xs"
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
        className="size-7 text-muted-foreground"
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
        className="size-7 text-muted-foreground"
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
