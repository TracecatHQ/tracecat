"use client"

import { PlusIcon, XIcon } from "lucide-react"
import type { KnowledgeEntityType } from "@/client"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { KNOWLEDGE_ENTITY_TYPE_LABELS } from "@/lib/knowledge"
import { isKeyOf } from "@/lib/triage"

const PLACEHOLDERS: Record<KnowledgeEntityType, string> = {
  hostname: "web-01.corp.example",
  ip_address: "203.0.113.10",
  subnet: "203.0.113.0/24",
  mac_address: "00:00:5e:00:53:af",
  user_name: "svc-backup",
  email_address: "ops@example.com",
  url_string: "https://example.com/health",
  file_name: "backup.ps1",
  hash: "SHA-256, SHA-1 or MD5",
  process_name: "veeam.exe",
  command_line: "backup.ps1 -Full",
  resource_uid: "arn:aws:iam::123456789012:role/ci-*",
  account_uid: "123456789012",
  group_name: "Domain Admins",
  http_user_agent: "curl/8.5.0",
  registry_key_path: "HKLM\\Software\\Example\\Run",
  fingerprint: "JA3 or JA4",
  message_uid: "id@mail.example.com",
  domain: "*.example.com",
  other: "Exact value",
}

/** One entity being edited. */
export interface EntityDraft {
  /** Identity of the row, kept while its value changes. */
  key: string
  type: KnowledgeEntityType
  value: string
}

/** Start an empty entity row. */
export function newEntityDraft(): EntityDraft {
  return { key: crypto.randomUUID(), type: "hostname", value: "" }
}

/** Props for {@link KnowledgeEntityRows}. */
export interface KnowledgeEntityRowsProps {
  rows: EntityDraft[]
  onRowsChange: (rows: EntityDraft[]) => void
  /** Why the API refused a row, by row key. */
  errors: Partial<Record<string, string>>
}

/** The typed values an entry matches on, one per row. */
export function KnowledgeEntityRows({
  rows,
  onRowsChange,
  errors,
}: KnowledgeEntityRowsProps) {
  function change(key: string, patch: Partial<EntityDraft>) {
    onRowsChange(
      rows.map((row) => (row.key === key ? { ...row, ...patch } : row))
    )
  }
  return (
    <div className="flex flex-col gap-1.5">
      {rows.map((row, index) => {
        const error = errors[row.key]
        const errorId = `entity-${row.key}-error`
        return (
          <div key={row.key} className="flex flex-col gap-1">
            <div className="flex items-center gap-1.5">
              <Select
                value={row.type}
                onValueChange={(value) => {
                  if (isKeyOf(KNOWLEDGE_ENTITY_TYPE_LABELS, value)) {
                    change(row.key, { type: value })
                  }
                }}
              >
                <SelectTrigger
                  aria-label={`Entity ${index + 1} type`}
                  className="h-8 w-32 shrink-0 text-xs"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {Object.entries(KNOWLEDGE_ENTITY_TYPE_LABELS).map(
                    ([type, label]) => (
                      <SelectItem key={type} value={type}>
                        {label}
                      </SelectItem>
                    )
                  )}
                </SelectContent>
              </Select>
              <Input
                aria-label={`Entity ${index + 1} value`}
                aria-invalid={Boolean(error)}
                aria-describedby={error ? errorId : undefined}
                value={row.value}
                maxLength={256}
                placeholder={PLACEHOLDERS[row.type]}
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
                className="pl-[134px] text-xs text-destructive"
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
