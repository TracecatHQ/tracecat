"use client"

import { type FormEvent, useState } from "react"
import type {
  Filter_Input,
  TableTriggerConfigRead,
  TableTriggerOperation,
} from "@/client"
import {
  type ConditionErrors,
  describeFilter,
  draftFromFilter,
  type FilterDraft,
  fieldOfApiError,
  filterableColumns,
  filterFromDraft,
  hasInexactNumber,
  localizeDraft,
  validateDraft,
} from "@/components/triggers/table/table-filter"
import { TableFilterBuilder } from "@/components/triggers/table/table-filter-builder"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import { TriggerFormError } from "@/components/triggers/trigger-form-fields"
import type { TriggerKindFormProps } from "@/components/triggers/trigger-kind-types"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { getErrorStatus } from "@/lib/errors"
import { useGetTable, useListTables } from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

const OPERATIONS: { value: TableTriggerOperation; label: string }[] = [
  { value: "insert", label: "Row inserted" },
  { value: "update", label: "Row updated" },
]

/** Props for {@link TableTriggerForm}. */
export interface TableTriggerFormProps extends TriggerKindFormProps {
  /** The saved settings when editing; the table then can't change. */
  initial?: TableTriggerConfigRead
}

/**
 * Settings for a table trigger: its table, the row changes it fires on, and
 * column conditions rows must match. Creates a trigger in the create dialog,
 * and edits one (all but its table) on the trigger page.
 */
export function TableTriggerForm({
  formId,
  pending,
  onSubmit,
  initial,
}: TableTriggerFormProps) {
  const workspaceId = useWorkspaceId()
  const editing = initial !== undefined
  const [tableId, setTableId] = useState(initial?.table_id ?? "")
  const [operations, setOperations] = useState<TableTriggerOperation[]>(
    initial?.operations ?? ["insert"]
  )
  // `null` when the stored filter has a shape the builder can't edit; it is
  // then kept as it is unless replaced.
  const [draft, setDraft] = useState<FilterDraft | null>(() =>
    draftFromFilter(initial?.filter)
  )
  const [localizedFor, setLocalizedFor] = useState<string | null>(null)
  const [tableError, setTableError] = useState<string | null>(null)
  const [operationsError, setOperationsError] = useState<string | null>(null)
  const [conditionErrors, setConditionErrors] = useState<ConditionErrors>({})
  const [filterError, setFilterError] = useState<string | null>(null)
  const [formError, setFormError] = useState<string | null>(null)

  const { tables, tablesIsLoading } = useListTables(
    { workspaceId },
    { enabled: !editing }
  )
  const {
    table,
    tableIsLoading,
    tableError: tableLoadError,
  } = useGetTable({ workspaceId, tableId }, { enabled: Boolean(tableId) })
  const columns = table ? filterableColumns(table.columns) : []

  // A stored timestamp shows in the input as local time, once the column
  // types are known.
  if (editing && table && draft && localizedFor !== table.id) {
    setLocalizedFor(table.id)
    setDraft(localizeDraft(draft, filterableColumns(table.columns)))
  }

  let tablePlaceholder = "Select a table"
  if (tablesIsLoading) {
    tablePlaceholder = "Loading tables…"
  } else if ((tables ?? []).length === 0) {
    tablePlaceholder = "No tables yet"
  }

  function pickTable(next: string) {
    setTableId(next)
    setTableError(null)
    // The conditions named the other table's columns.
    setDraft({ match: "and", conditions: [] })
    setConditionErrors({})
    setFilterError(null)
  }

  function toggleOperation(operation: TableTriggerOperation, on: boolean) {
    setOperationsError(null)
    setOperations((current) =>
      on
        ? [...current.filter((each) => each !== operation), operation]
        : current.filter((each) => each !== operation)
    )
  }

  function showApiError(error: unknown) {
    const message = describeTriggerError(error)
    const field = fieldOfApiError(message)
    const keys =
      field && draft
        ? draft.conditions
            .filter((condition) => condition.field === field)
            .map((condition) => condition.key)
        : []
    if (keys.length > 0) {
      setConditionErrors(Object.fromEntries(keys.map((key) => [key, message])))
      return
    }
    if (field || /filter/i.test(message)) {
      setFilterError(message)
      return
    }
    if (getErrorStatus(error) === 404 && /table/i.test(message)) {
      setTableError("This table doesn't exist anymore. Pick another table.")
      return
    }
    setFormError(message)
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setTableError(null)
    setOperationsError(null)
    setConditionErrors({})
    setFilterError(null)
    setFormError(null)
    let invalid = false
    if (!tableId) {
      setTableError("Pick a table.")
      invalid = true
    }
    if (operations.length === 0) {
      setOperationsError("Pick at least one row change.")
      invalid = true
    }
    let filter: Filter_Input | null = null
    if (draft === null) {
      // Kept as stored: read and write shapes are the same tree.
      filter = (initial?.filter as Filter_Input | null | undefined) ?? null
    } else if (tableId) {
      if (!table) {
        setFormError("Loading the table's columns. Try again in a moment.")
        return
      }
      const errors = validateDraft(draft, columns)
      if (Object.keys(errors).length > 0) {
        setConditionErrors(errors)
        invalid = true
      }
      filter = filterFromDraft(draft, columns)
    }
    if (invalid) {
      return
    }
    if (hasInexactNumber(filter)) {
      setFilterError(
        "This filter holds a whole number larger than 9007199254740991, which the browser can't keep exact. Replace that condition, or change the filter through the API or MCP."
      )
      return
    }
    try {
      await onSubmit(async () => ({
        kind: "table",
        table_id: tableId,
        operations,
        filter,
      }))
    } catch (error) {
      showApiError(error)
    }
  }

  return (
    <form id={formId} className="space-y-4" onSubmit={handleSubmit}>
      <div className="space-y-2">
        <Label className="text-xs">Table</Label>
        {editing ? (
          <p className="text-xs">{initial.table_name}</p>
        ) : (
          <Select
            value={tableId}
            onValueChange={pickTable}
            disabled={pending || tablesIsLoading}
          >
            <SelectTrigger
              className="text-xs"
              aria-label="Table"
              aria-invalid={Boolean(tableError)}
            >
              <SelectValue placeholder={tablePlaceholder} />
            </SelectTrigger>
            <SelectContent>
              {(tables ?? []).map((each) => (
                <SelectItem key={each.id} value={each.id} className="text-xs">
                  {each.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <p className="text-xs text-muted-foreground">
          {editing
            ? "A trigger's table can't change. To watch another table, create another trigger."
            : "The table can't change after create. Deleting the table deletes this trigger."}
        </p>
        {tableError ? (
          <p className="text-xs text-destructive">{tableError}</p>
        ) : null}
      </div>

      <fieldset className="space-y-2" disabled={pending}>
        <legend className="mb-2 text-xs font-medium">Fires when</legend>
        <div className="flex flex-wrap gap-x-6 gap-y-2">
          {OPERATIONS.map((operation) => (
            <div key={operation.value} className="flex items-center gap-2">
              <Checkbox
                id={`table-trigger-operation-${operation.value}`}
                checked={operations.includes(operation.value)}
                disabled={pending}
                onCheckedChange={(checked) =>
                  toggleOperation(operation.value, checked === true)
                }
              />
              <Label
                htmlFor={`table-trigger-operation-${operation.value}`}
                className="text-xs font-normal"
              >
                {operation.label}
              </Label>
            </div>
          ))}
        </div>
        <p className="text-xs text-muted-foreground">
          Each matching row starts the targets once. A write that changes
          nothing doesn&apos;t fire.
        </p>
        {operationsError ? (
          <p className="text-xs text-destructive">{operationsError}</p>
        ) : null}
      </fieldset>

      <div className="space-y-2">
        <Label className="text-xs">Only rows where</Label>
        {initial?.filter_error ? (
          <p className="rounded-md border border-destructive/40 px-3 py-2 text-xs text-destructive">
            {initial.filter_error}
          </p>
        ) : null}
        <FilterField
          tableId={tableId}
          tableLoading={tableIsLoading}
          tableLoadError={
            tableLoadError ? describeTriggerError(tableLoadError) : null
          }
          draft={draft}
          storedFilter={initial?.filter}
          columns={columns}
          errors={conditionErrors}
          disabled={pending}
          onDraftChange={(next) => {
            setDraft(next)
            setConditionErrors({})
            setFilterError(null)
          }}
        />
        {filterError ? (
          <p className="whitespace-pre-line text-xs text-destructive">
            {filterError}
          </p>
        ) : null}
      </div>
      <TriggerFormError message={formError} />
    </form>
  )
}

/** The filter builder, or what stands in for it until it can show. */
function FilterField({
  tableId,
  tableLoading,
  tableLoadError,
  draft,
  storedFilter,
  columns,
  errors,
  disabled,
  onDraftChange,
}: {
  tableId: string
  tableLoading: boolean
  tableLoadError: string | null
  draft: FilterDraft | null
  storedFilter: TableTriggerConfigRead["filter"]
  columns: ReturnType<typeof filterableColumns>
  errors: ConditionErrors
  disabled: boolean
  onDraftChange: (draft: FilterDraft) => void
}) {
  if (draft === null && storedFilter) {
    return (
      <div className="space-y-2 rounded-md border px-3 py-2">
        <p className="font-mono text-xs">{describeFilter(storedFilter)}</p>
        <p className="text-xs text-muted-foreground">
          This form can&apos;t edit this filter: it has nested groups, a text
          value that spans lines, or an empty value in a list. It stays as it is
          unless you replace it.
        </p>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-7 text-xs"
          disabled={disabled}
          onClick={() => onDraftChange({ match: "and", conditions: [] })}
        >
          Replace filter
        </Button>
      </div>
    )
  }
  if (!tableId) {
    return (
      <p className="text-xs text-muted-foreground">
        Pick a table to add column conditions.
      </p>
    )
  }
  if (tableLoading) {
    return <p className="text-xs text-muted-foreground">Loading columns…</p>
  }
  if (tableLoadError) {
    return (
      <p className="text-xs text-destructive">
        Couldn&apos;t load the table&apos;s columns. {tableLoadError}
      </p>
    )
  }
  return (
    <div className="space-y-2">
      <TableFilterBuilder
        draft={draft ?? { match: "and", conditions: [] }}
        onChange={onDraftChange}
        columns={columns}
        errors={errors}
        disabled={disabled}
      />
      <p className="text-xs text-muted-foreground">
        {draft && draft.conditions.length > 0
          ? "Checked against the row as written."
          : "No conditions: every row fires."}{" "}
        JSON and multi-select columns can&apos;t be filtered on.
      </p>
    </div>
  )
}
