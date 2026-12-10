"use client"

import type { CompletionContext } from "@codemirror/autocomplete"
import { EditorState, type Extension } from "@codemirror/state"
import {
  type ReactNode,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react"
import { Document, parseDocument } from "yaml"
import type {
  CaseFieldReadMinimal,
  CaseTypeTask,
  CaseTypeTaskGroup_Input,
  ResponseActionRead,
  TableReadMinimal,
} from "@/client"
import { CaseTypeIcon } from "@/components/cases/case-type-badge"
import {
  type CompletionOptions,
  completeCaseType,
  responseActionHover,
  responseActionTitles,
} from "@/components/cases/case-type-completion"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import { tracecatSyntaxHighlighting } from "@/components/editor/codemirror/syntax-highlight"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import {
  CASE_TYPE_NAME_MAX_LENGTH,
  type CaseTypeDraft,
  caseTypeDraftToYaml,
  commentResponseActions,
  compactCaseTypeTask,
  parseCaseTypeTaskGroups,
  parseCaseTypeTasks,
  readCaseTypeYamlDraft,
} from "@/lib/case-type-yaml"

/** Form editor for a parsed case type draft. */
export function CaseTypeForm({
  draft,
  onChange,
  onValidChange,
  isEdit,
  fields,
  tables,
  responseActions,
}: {
  draft: CaseTypeDraft
  onChange: (draft: CaseTypeDraft) => void
  /** Notifies the parent when any inline YAML task field becomes invalid or valid again. */
  onValidChange?: (valid: boolean) => void
  isEdit: boolean
  fields: CaseFieldReadMinimal[]
  tables: TableReadMinimal[]
  responseActions: ResponseActionRead[]
}) {
  const taskFieldErrorsRef = useRef({ task_groups: false, tasks: false })

  useEffect(() => () => onValidChange?.(true), [onValidChange])

  function handleTaskFieldErrorChange(
    field: "task_groups" | "tasks",
    hasError: boolean
  ) {
    if (taskFieldErrorsRef.current[field] === hasError) {
      return
    }
    taskFieldErrorsRef.current = {
      ...taskFieldErrorsRef.current,
      [field]: hasError,
    }
    onValidChange?.(
      !taskFieldErrorsRef.current.task_groups &&
        !taskFieldErrorsRef.current.tasks
    )
  }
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
  const completionOptions = useMemo<CompletionOptions>(
    () => ({
      fields: fields.filter((field) => !field.reserved),
      tables,
      responseActions,
    }),
    [fields, tables, responseActions]
  )

  function update(patch: Partial<CaseTypeDraft>) {
    onChange({ ...draft, ...patch })
  }

  function updateDefinition(patch: Partial<CaseTypeDraft["definition"]>) {
    update({ definition: { ...draft.definition, ...patch } })
  }

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="space-y-6 px-4 py-5 sm:px-6">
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
          description="Groups of tasks created on every case of this type. Titles and descriptions accept `${{ case.fields.<field> }}`; descriptions also accept `${{ case.tables.<table> }}`."
        >
          <TaskYamlField
            root="task_groups"
            value={draft.definition.task_groups ?? []}
            draft={draft}
            options={completionOptions}
            onChange={onChange}
            onErrorChange={(hasError) =>
              handleTaskFieldErrorChange("task_groups", hasError)
            }
          />
        </FormSection>
        <FormSection
          label="Tasks"
          description="Tasks created outside any group."
        >
          <TaskYamlField
            root="tasks"
            value={draft.definition.tasks ?? []}
            draft={draft}
            options={completionOptions}
            onChange={onChange}
            onErrorChange={(hasError) =>
              handleTaskFieldErrorChange("tasks", hasError)
            }
          />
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

type TaskYamlValue =
  | { root: "task_groups"; value: CaseTypeTaskGroup_Input[] }
  | { root: "tasks"; value: CaseTypeTask[] }

type TaskYamlFieldProps = TaskYamlValue & {
  draft: CaseTypeDraft
  options: CompletionOptions
  onChange: (draft: CaseTypeDraft) => void
  onErrorChange?: (hasError: boolean) => void
}

function TaskYamlField(props: TaskYamlFieldProps) {
  const { root, draft, options, onChange, onErrorChange } = props
  const [text, setText] = useState(() => {
    if (props.value.length === 0) {
      return ""
    }
    const doc = new Document(compactTaskYamlValue(props))
    commentResponseActions(doc, responseActionTitles(options.responseActions))
    return doc.toString({ lineWidth: 0 })
  })
  const [error, setError] = useState<string | null>(null)
  const optionsRef = useRef(options)
  optionsRef.current = options
  const [extensions] = useState<Extension[]>(() => {
    const languageData = [
      {
        autocomplete: (context: CompletionContext) =>
          completeCaseType(context, optionsRef.current, root),
      },
    ]
    return [
      tracecatSyntaxHighlighting,
      EditorState.languageData.of(() => languageData),
      responseActionHover(() => optionsRef.current.responseActions),
    ]
  })

  function invalidListMessage(): string {
    return root === "task_groups"
      ? "Must be a list of task groups"
      : "Must be a list of tasks"
  }

  function updateError(nextError: string | null) {
    setError(nextError)
    onErrorChange?.(nextError !== null)
  }

  function applyCandidate(candidate: CaseTypeDraft) {
    if (readCaseTypeYamlDraft(caseTypeDraftToYaml(candidate)) !== null) {
      onChange(candidate)
      updateError(null)
    } else {
      updateError(invalidListMessage())
    }
  }

  function handleChange(nextText: string) {
    setText(nextText)
    if (!nextText.trim()) {
      applyCandidate({
        ...draft,
        definition:
          root === "task_groups"
            ? { ...draft.definition, task_groups: [] }
            : { ...draft.definition, tasks: [] },
      })
      return
    }

    let parsed: unknown
    try {
      const document = parseDocument(nextText)
      if (document.errors.length > 0) {
        updateError("Invalid YAML")
        return
      }
      parsed = document.toJS()
    } catch {
      updateError("Invalid YAML")
      return
    }

    if (root === "task_groups") {
      const taskGroups = parseCaseTypeTaskGroups(parsed)
      if (taskGroups === null) {
        updateError(invalidListMessage())
        return
      }
      applyCandidate({
        ...draft,
        definition: { ...draft.definition, task_groups: taskGroups },
      })
      return
    }

    const tasks = parseCaseTypeTasks(parsed)
    if (tasks === null) {
      updateError(invalidListMessage())
      return
    }
    applyCandidate({
      ...draft,
      definition: { ...draft.definition, tasks },
    })
  }

  const placeholder =
    root === "task_groups"
      ? "- title: Triage\n  tasks:\n    - title: Review ${{ case.fields.<field> }}"
      : "- title: Notify owner\n  priority: high"

  return (
    <div>
      <div className="relative rounded-md border-[0.5px] border-border">
        <CodeEditor
          value={text}
          onChange={handleChange}
          language="yaml"
          extensions={extensions}
          placeholder={placeholder}
          wrapLongLines
          className="[&_.cm-editor]:min-h-[120px] [&_.cm-editor]:border-0"
        />
      </div>
      {error && <p className="mt-1 text-xs text-destructive">{error}</p>}
    </div>
  )
}

function compactTaskYamlValue(
  input: TaskYamlValue
): CaseTypeTaskGroup_Input[] | CaseTypeTask[] {
  if (input.root === "tasks") {
    return input.value.map(compactCaseTypeTask)
  }
  return input.value.map((group) => {
    if (!group.tasks) {
      return group
    }
    return {
      ...group,
      tasks: group.tasks.map(compactCaseTypeTask),
    }
  })
}
