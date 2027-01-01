"use client"

import { PlusIcon, XIcon } from "lucide-react"
import type { KnowledgeEntityType } from "@/client"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  KNOWLEDGE_ENTITY_GROUPS,
  KNOWLEDGE_ENTITY_TYPES,
} from "@/lib/knowledge"
import { isKeyOf } from "@/lib/triage"

/** One entity being edited. */
export interface EntityDraft {
  /** Identity of the row, kept while its value changes. */
  key: string
  type: KnowledgeEntityType
  value: string
  /** Why the API refused the row, until it is edited. */
  error?: string
}

/** Start an empty entity row. */
export function newEntityDraft(): EntityDraft {
  return { key: crypto.randomUUID(), type: "hostname", value: "" }
}

/** Props for {@link KnowledgeEntityRows}. */
export interface KnowledgeEntityRowsProps {
  rows: EntityDraft[]
  onRowsChange: (rows: EntityDraft[]) => void
}

/** The typed values an entry matches on, one per row. */
export function KnowledgeEntityRows({
  rows,
  onRowsChange,
}: KnowledgeEntityRowsProps) {
  function change(
    key: string,
    patch: Pick<Partial<EntityDraft>, "type" | "value">
  ) {
    onRowsChange(
      rows.map((row) =>
        row.key === key ? { ...row, ...patch, error: undefined } : row
      )
    )
  }
  return (
    <div className="flex flex-col gap-1.5">
      {rows.map((row, index) => {
        const { error } = row
        const type = KNOWLEDGE_ENTITY_TYPES[row.type]
        const errorId = `entity-${row.key}-error`
        return (
          <div key={row.key} className="flex flex-col gap-1">
            <div className="flex items-center gap-1.5">
              <Select
                value={row.type}
                onValueChange={(value) => {
                  if (isKeyOf(KNOWLEDGE_ENTITY_TYPES, value)) {
                    change(row.key, { type: value })
                  }
                }}
              >
                <SelectTrigger
                  aria-label={`Entity ${index + 1} type`}
                  className="h-8 w-36 shrink-0 text-xs"
                >
                  <SelectValue>{type.label}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {KNOWLEDGE_ENTITY_GROUPS.map((group) => (
                    <SelectGroup key={group}>
                      <SelectLabel className="font-normal text-muted-foreground">
                        {group}
                      </SelectLabel>
                      {Object.entries(KNOWLEDGE_ENTITY_TYPES)
                        .filter(([, info]) => info.group === group)
                        .map(([value, { label, detail }]) => (
                          <SelectItem key={value} value={value}>
                            {detail ? `${label} (${detail})` : label}
                          </SelectItem>
                        ))}
                    </SelectGroup>
                  ))}
                </SelectContent>
              </Select>
              <Input
                aria-label={`Entity ${index + 1} value`}
                aria-invalid={Boolean(error)}
                aria-describedby={error ? errorId : undefined}
                value={row.value}
                placeholder={type.placeholder}
                onChange={(event) =>
                  change(row.key, { value: event.target.value })
                }
                className="h-8 font-mono text-xs"
              />
              <Button
                type="button"
                size="icon"
                variant="ghost"
                className="size-8 shrink-0"
                aria-label={`Remove entity ${index + 1}`}
                onClick={() =>
                  onRowsChange(rows.filter((item) => item.key !== row.key))
                }
              >
                <XIcon className="size-3.5" />
              </Button>
            </div>
            {error ? (
              <p
                id={errorId}
                role="alert"
                className="pl-[150px] text-xs text-destructive"
              >
                {error}
              </p>
            ) : null}
          </div>
        )
      })}
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="h-7 w-fit"
        onClick={() => onRowsChange([...rows, newEntityDraft()])}
      >
        <PlusIcon className="mr-1 size-3.5" />
        Add entity
      </Button>
    </div>
  )
}
