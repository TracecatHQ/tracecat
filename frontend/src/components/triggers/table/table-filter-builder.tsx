"use client"

import { PlusIcon, XIcon } from "lucide-react"
import { MultiTagCommandInput } from "@/components/tags-input"
import {
  type ConditionDraft,
  type ConditionErrors,
  type DraftOp,
  emptyCondition,
  type FilterColumn,
  type FilterDraft,
  type FilterMatch,
  isListOp,
  isValueless,
  opLabel,
  opsFor,
} from "@/components/triggers/table/table-filter"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { ToggleTabs } from "@/components/ui/toggle-tabs"

/** Props for {@link TableFilterBuilder}. */
export interface TableFilterBuilderProps {
  draft: FilterDraft
  onChange: (draft: FilterDraft) => void
  /** The columns conditions can name, from `filterableColumns`. */
  columns: FilterColumn[]
  /** A message under each condition, by condition key. */
  errors: ConditionErrors
  disabled: boolean
}

/**
 * Column conditions for a table trigger: each a column, an operation the
 * column's type allows, and a value; joined by "all" or "any". No
 * conditions matches every row.
 */
export function TableFilterBuilder({
  draft,
  onChange,
  columns,
  errors,
  disabled,
}: TableFilterBuilderProps) {
  function updateCondition(key: string, next: Partial<ConditionDraft>) {
    onChange({
      ...draft,
      conditions: draft.conditions.map((condition) =>
        condition.key === key ? { ...condition, ...next } : condition
      ),
    })
  }

  return (
    <div className="space-y-2">
      {draft.conditions.length > 1 ? (
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <span>Match</span>
          <ToggleTabs<FilterMatch>
            size="sm"
            disabled={disabled}
            value={draft.match}
            onValueChange={(match) => onChange({ ...draft, match })}
            options={[
              { value: "and", content: "All" },
              { value: "or", content: "Any" },
            ]}
          />
          <span>of these conditions</span>
        </div>
      ) : null}
      {draft.conditions.map((condition, index) => (
        <ConditionRow
          key={condition.key}
          index={index}
          condition={condition}
          columns={columns}
          error={errors[condition.key]}
          disabled={disabled}
          onChange={(next) => updateCondition(condition.key, next)}
          onRemove={() =>
            onChange({
              ...draft,
              conditions: draft.conditions.filter(
                (each) => each.key !== condition.key
              ),
            })
          }
        />
      ))}
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="h-7 text-xs"
        disabled={disabled || columns.length === 0}
        onClick={() =>
          onChange({
            ...draft,
            conditions: [...draft.conditions, emptyCondition()],
          })
        }
      >
        <PlusIcon className="mr-1 size-3.5" />
        Add condition
      </Button>
    </div>
  )
}

function ConditionRow({
  index,
  condition,
  columns,
  error,
  disabled,
  onChange,
  onRemove,
}: {
  index: number
  condition: ConditionDraft
  columns: FilterColumn[]
  error: string | undefined
  disabled: boolean
  onChange: (next: Partial<ConditionDraft>) => void
  onRemove: () => void
}) {
  const column = columns.find((each) => each.name === condition.field)
  const ops = column ? opsFor(column) : []
  const errorId = `table-filter-condition-${condition.key}-error`
  const label = `Condition ${index + 1}`
  // A stored filter can name a column that was deleted since.
  const columnPlaceholder =
    condition.field && !column ? "Deleted column" : "Column"

  function pickColumn(name: string) {
    if (!name) {
      return
    }
    const next = columns.find((each) => each.name === name)
    const nextOps = next ? opsFor(next) : []
    // Keep the operation when the new column allows it; values may not fit
    // the new type, so they start empty.
    const op = nextOps.includes(condition.op) ? condition.op : "eq"
    onChange({
      field: name,
      op,
      value: "",
      values: [],
      stored: undefined,
      storedList: undefined,
    })
  }

  return (
    <div
      role="group"
      aria-label={label}
      aria-describedby={error ? errorId : undefined}
      className="space-y-1 rounded-md border p-2"
    >
      {/* Column and operation share a line; the value gets the full width
          under them, since a dialog row is too narrow for all three. */}
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1 space-y-2">
          <div className="flex gap-2">
            <Select
              value={column ? condition.field : ""}
              onValueChange={pickColumn}
              disabled={disabled}
            >
              <SelectTrigger
                className="h-8 min-w-0 flex-1 text-xs"
                aria-label={`${label} column`}
                aria-invalid={Boolean(error) && !column}
              >
                <SelectValue placeholder={columnPlaceholder} />
              </SelectTrigger>
              <SelectContent>
                {columns.map((each) => (
                  <SelectItem
                    key={each.name}
                    value={each.name}
                    className="text-xs"
                  >
                    {each.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Select
              value={column ? condition.op : ""}
              // Radix reports "" when the options change under a value; that
              // isn't a pick.
              onValueChange={(op) => {
                if (op) onChange({ op: op as DraftOp })
              }}
              disabled={disabled || !column}
            >
              <SelectTrigger
                className="h-8 min-w-0 flex-1 text-xs"
                aria-label={`${label} operation`}
              >
                <SelectValue placeholder="Operation" />
              </SelectTrigger>
              <SelectContent>
                {ops.map((op) => (
                  <SelectItem key={op} value={op} className="text-xs">
                    {opLabel(op, column)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          {column && !isValueless(condition.op) ? (
            <ConditionValue
              label={`${label} value`}
              column={column}
              condition={condition}
              invalid={Boolean(error)}
              disabled={disabled}
              onChange={onChange}
            />
          ) : null}
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-8 shrink-0 text-muted-foreground"
          aria-label={`Remove ${label.toLowerCase()}`}
          disabled={disabled}
          onClick={onRemove}
        >
          <XIcon className="size-3.5" />
        </Button>
      </div>
      {error ? (
        <p id={errorId} className="text-xs text-destructive">
          {error}
        </p>
      ) : null}
    </div>
  )
}

/** The value field for a condition, by the column's type and the operation. */
function ConditionValue({
  label,
  column,
  condition,
  invalid,
  disabled,
  onChange,
}: {
  label: string
  column: FilterColumn
  condition: ConditionDraft
  invalid: boolean
  disabled: boolean
  onChange: (next: Partial<ConditionDraft>) => void
}) {
  const options = column.options ?? []
  if (isListOp(condition.op) && column.type === "TEXT") {
    // One value per line: a tag input trims, and text values keep spaces.
    return (
      <Textarea
        aria-label={label}
        aria-invalid={invalid}
        className="min-h-16 text-xs"
        placeholder="One value per line"
        value={condition.values.join("\n")}
        disabled={disabled}
        onChange={(event) =>
          onChange({ values: event.target.value.split("\n") })
        }
      />
    )
  }
  if (isListOp(condition.op)) {
    const isSelect = column.type === "SELECT"
    return (
      <MultiTagCommandInput
        value={condition.values}
        onChange={(values) => onChange({ values })}
        suggestions={options.map((option) => ({
          id: option,
          label: option,
          value: option,
        }))}
        searchKeys={["label"]}
        allowCustomTags={!isSelect}
        disableSuggestions={!isSelect}
        placeholder={isSelect ? "Pick values" : "Type a value, press Enter"}
        disabled={disabled}
        inputAria={{ "aria-invalid": invalid }}
      />
    )
  }
  if (column.type === "BOOLEAN" || column.type === "SELECT") {
    const choices = column.type === "BOOLEAN" ? ["true", "false"] : options
    return (
      <Select
        value={condition.value}
        onValueChange={(value) => onChange({ value })}
        disabled={disabled}
      >
        <SelectTrigger
          className="h-8 text-xs"
          aria-label={label}
          aria-invalid={invalid}
        >
          <SelectValue placeholder="Value" />
        </SelectTrigger>
        <SelectContent>
          {choices.map((choice) => (
            <SelectItem key={choice} value={choice} className="text-xs">
              {choice}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    )
  }
  let type = "text"
  if (column.type === "DATE") {
    type = "date"
  } else if (column.type === "TIMESTAMPTZ") {
    type = "datetime-local"
  }
  return (
    <Input
      type={type}
      inputMode={
        column.type === "INTEGER" || column.type === "NUMERIC"
          ? "decimal"
          : undefined
      }
      aria-label={label}
      aria-invalid={invalid}
      className="h-8 text-xs"
      placeholder="Value"
      value={condition.value}
      maxLength={1000}
      // Seconds, so an unchanged stored timestamp saves as it was.
      step={type === "datetime-local" ? 1 : undefined}
      disabled={disabled}
      onChange={(event) => onChange({ value: event.target.value })}
    />
  )
}
