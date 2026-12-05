"use client"

import type {
  CaseFieldReadMinimal,
  ResponseActionRead,
  TableReadMinimal,
} from "@/client"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  CASE_TYPE_SCHEMA_KEYS,
  CASE_TYPE_SCHEMA_TASK_KEYS,
  type CaseTypeSchemaKey,
} from "@/lib/case-type-yaml"
import { cn } from "@/lib/utils"

interface CaseTypeSchemaPaneProps {
  fields: CaseFieldReadMinimal[]
  tables: TableReadMinimal[]
  responseActions: ResponseActionRead[]
  /** Insert text at the editor's cursor. */
  onInsert: (text: string) => void
  className?: string
}

/**
 * Reference beside the case type editor: every key with its type, and the
 * workspace's fields, tables and response actions. Clicking an entry inserts
 * it at the cursor.
 */
export function CaseTypeSchemaPane({
  fields,
  tables,
  responseActions,
  onInsert,
  className,
}: CaseTypeSchemaPaneProps) {
  return (
    <aside
      aria-label="Case type schema"
      className={cn("flex min-h-0 flex-col border-l", className)}
    >
      <ScrollArea className="min-h-0 flex-1">
        <div className="flex flex-col gap-4 p-3 text-xs">
          <SchemaKeys
            title="Keys"
            keys={CASE_TYPE_SCHEMA_KEYS}
            onInsert={onInsert}
          />
          <SchemaKeys
            title="Task keys"
            keys={CASE_TYPE_SCHEMA_TASK_KEYS}
            onInsert={onInsert}
          />
          <SchemaSection title="Expressions">
            <p className="px-1.5 text-muted-foreground">
              Task and group titles may hold a field value; task descriptions
              may also hold a table of the case&apos;s linked rows.
            </p>
            <SchemaItem
              label="${{ case.fields.<field> }}"
              onClick={() => onInsert("${{ case.fields. }}")}
            />
            <SchemaItem
              label="${{ case.tables.<table> }}"
              onClick={() => onInsert("${{ case.tables. }}")}
            />
          </SchemaSection>
          <SchemaSection title="Fields" empty={fields.length === 0}>
            {fields.map((field) => (
              <SchemaItem
                key={field.id}
                label={field.id}
                detail={field.type}
                onClick={() => onInsert(field.id)}
              />
            ))}
          </SchemaSection>
          <SchemaSection title="Tables" empty={tables.length === 0}>
            {tables.map((table) => (
              <SchemaItem
                key={table.id}
                label={table.name}
                onClick={() => onInsert(table.name)}
              />
            ))}
          </SchemaSection>
          <SchemaSection
            title="Response actions"
            empty={responseActions.length === 0}
          >
            {responseActions.map((action) => (
              <SchemaItem
                key={action.id}
                label={action.title}
                detail={action.id}
                onClick={() => onInsert(action.id)}
              />
            ))}
          </SchemaSection>
        </div>
      </ScrollArea>
    </aside>
  )
}

function SchemaKeys({
  title,
  keys,
  onInsert,
}: {
  title: string
  keys: readonly CaseTypeSchemaKey[]
  onInsert: (text: string) => void
}) {
  return (
    <SchemaSection title={title}>
      {keys.map((key) => (
        <button
          key={key.key}
          type="button"
          title={`Insert ${key.key}`}
          className="flex w-full flex-col gap-0.5 rounded-sm px-1.5 py-1 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          onClick={() => onInsert(key.snippet)}
        >
          <span className="flex items-baseline gap-1.5">
            <span className="font-mono text-foreground">{key.key}</span>
            <span className="text-muted-foreground">{key.type}</span>
            {key.required && (
              <span className="ml-auto text-muted-foreground">Required</span>
            )}
          </span>
          <span className="text-muted-foreground">{key.description}</span>
        </button>
      ))}
    </SchemaSection>
  )
}

function SchemaSection({
  title,
  empty = false,
  children,
}: {
  title: string
  empty?: boolean
  children: React.ReactNode
}) {
  return (
    <section className="flex flex-col gap-0.5">
      <h3 className="px-1.5 pb-1 font-medium text-muted-foreground">{title}</h3>
      {empty ? (
        <p className="px-1.5 text-muted-foreground">None in this workspace</p>
      ) : (
        children
      )}
    </section>
  )
}

function SchemaItem({
  label,
  detail,
  onClick,
}: {
  label: string
  detail?: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      title={`Insert ${label}`}
      className="flex w-full min-w-0 items-baseline gap-2 rounded-sm px-1.5 py-1 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
      onClick={onClick}
    >
      <span className="min-w-0 truncate font-mono">{label}</span>
      {detail && (
        <span className="ml-auto min-w-0 truncate text-muted-foreground">
          {detail}
        </span>
      )}
    </button>
  )
}
