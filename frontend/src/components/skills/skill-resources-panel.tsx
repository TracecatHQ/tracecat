"use client"

import { Plus, X } from "lucide-react"
import { useMemo, useRef, useState } from "react"
import type { ResourceAccess, ResourceKind } from "@/client"
import {
  RESOURCE_KIND_UI,
  ResourceAccessSelect,
} from "@/components/agents/resource-binding-controls"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  ListSearchField,
  ListSearchToggle,
  TOOL_LIST_BLEED,
  TOOL_LIST_INSET,
} from "@/components/tools/tool-selection-list"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { toast } from "@/components/ui/use-toast"
import { useGetCase } from "@/lib/hooks"
import {
  MAX_SKILL_RESOURCES,
  readSkillFrontmatterResources,
  type SkillResourceDeclarations,
  updateSkillFrontmatterResources,
} from "@/lib/skill-resources"
import { cn } from "@/lib/utils"

const ROW = cn(
  "group flex h-11 min-w-0 items-center gap-2 border-b border-border/50",
  TOOL_LIST_BLEED,
  TOOL_LIST_INSET
)

interface SkillResourcesPanelProps {
  workspaceId: string
  frontmatter: string
  onChange: (frontmatter: string) => void
}

interface ResourceRowProps {
  kind: ResourceKind
  /** Stored reference: table name or case ID. */
  label: string
  /** Shown and searched: table name or case number. */
  display: string
  access: ResourceAccess
  search: string
  onAccessChange: (access: ResourceAccess) => void
  onRemove: () => void
}

/** One declared resource; hidden when its display name misses the search. */
function ResourceRow({
  kind,
  label,
  display,
  access,
  search,
  onAccessChange,
  onRemove,
}: ResourceRowProps) {
  if (!display.toLowerCase().includes(search)) return null
  const Icon = RESOURCE_KIND_UI[kind].icon
  return (
    <div className={ROW}>
      <span className="flex size-6 shrink-0 items-center justify-center rounded border text-muted-foreground">
        <Icon className="size-3.5" />
      </span>
      <span className="min-w-0 flex-1 truncate text-xs" title={label}>
        {display}
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-6 shrink-0 text-muted-foreground opacity-0 hover:text-destructive focus-visible:opacity-100 group-hover:opacity-100"
        onClick={onRemove}
        aria-label={`Remove ${label}`}
      >
        <X className="size-3" />
      </Button>
      <ResourceAccessSelect
        value={access}
        label={label}
        onChange={onAccessChange}
      />
    </div>
  )
}

/** Case row labelled by case number; the ID itself until it loads. */
function CaseResourceRow({
  workspaceId,
  caseId,
  ...props
}: Omit<ResourceRowProps, "kind" | "label" | "display"> & {
  workspaceId: string
  caseId: string
}) {
  const canReadCases = useScopeCheck("case:read") === true
  const { caseData } = useGetCase(
    { caseId, workspaceId },
    { enabled: canReadCases }
  )
  return (
    <ResourceRow
      {...props}
      kind="case"
      label={caseId}
      display={caseData?.short_id ?? caseId}
    />
  )
}

/**
 * Tables and cases backed by `metadata.resources` in the root SKILL.md
 * frontmatter, written the same way as the tools list writes `metadata.tools`.
 */
export function SkillResourcesPanel({
  workspaceId,
  frontmatter,
  onChange,
}: SkillResourcesPanelProps) {
  const state = useMemo(
    () => readSkillFrontmatterResources(frontmatter),
    [frontmatter]
  )
  const [pickerKind, setPickerKind] = useState<ResourceKind | null>(null)
  const [searchOpen, setSearchOpen] = useState(false)
  const [query, setQuery] = useState("")
  // The parent passes a new callback on every body keystroke.
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange

  if (!state.valid) {
    return (
      <div className="space-y-2 pt-4">
        <h3 className="text-xs font-medium">Resources</h3>
        <p className="text-xs text-destructive">{state.message}</p>
      </div>
    )
  }
  const { tables, cases } = state.resources

  function write(next: SkillResourceDeclarations) {
    onChangeRef.current(updateSkillFrontmatterResources(frontmatter, next))
  }

  function setAccess(
    kind: ResourceKind,
    index: number,
    access: ResourceAccess
  ) {
    if (kind === "table") {
      write({
        tables: tables.map((t, i) => (i === index ? { ...t, access } : t)),
        cases,
      })
    } else {
      write({
        tables,
        cases: cases.map((c, i) => (i === index ? { ...c, access } : c)),
      })
    }
  }

  function remove(kind: ResourceKind, index: number) {
    write({
      tables: kind === "table" ? tables.filter((_, i) => i !== index) : tables,
      cases: kind === "case" ? cases.filter((_, i) => i !== index) : cases,
    })
  }

  const search = query.trim().toLowerCase()
  const declared = { table: tables.length, case: cases.length }

  return (
    <div className="flex min-w-0 flex-col pt-4">
      <div
        className={cn(
          "flex items-center gap-2 border-b border-border/50 py-2",
          TOOL_LIST_BLEED,
          TOOL_LIST_INSET
        )}
      >
        <h3 className="text-xs font-medium">Resources</h3>
        <span className="text-xs text-muted-foreground">
          {tables.length + cases.length}
        </span>
        <ListSearchToggle
          className="ml-auto"
          label="Search resources"
          open={searchOpen}
          onOpenChange={(next) => {
            setSearchOpen(next)
            setQuery("")
          }}
        />
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 gap-1.5 text-xs shadow-none"
            >
              <Plus className="size-3.5" />
              Add
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            {(["table", "case"] as const).map((kind) => {
              const Icon = RESOURCE_KIND_UI[kind].icon
              return (
                <DropdownMenuItem
                  key={kind}
                  className="gap-2 text-xs"
                  disabled={declared[kind] >= MAX_SKILL_RESOURCES}
                  onSelect={() => setPickerKind(kind)}
                >
                  <Icon className="size-3.5" />
                  {RESOURCE_KIND_UI[kind].addLabel}
                </DropdownMenuItem>
              )
            })}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      {searchOpen && (
        <ListSearchField
          label="Filter resources"
          placeholder="Search resources"
          value={query}
          onChange={setQuery}
          onClose={() => {
            setSearchOpen(false)
            setQuery("")
          }}
        />
      )}
      {tables.map((table, index) => (
        <ResourceRow
          key={`table:${index}:${table.name}`}
          kind="table"
          label={table.name}
          display={table.name}
          access={table.access}
          search={search}
          onAccessChange={(access) => setAccess("table", index, access)}
          onRemove={() => remove("table", index)}
        />
      ))}
      {cases.map((entry, index) => (
        <CaseResourceRow
          key={`case:${index}:${entry.id}`}
          workspaceId={workspaceId}
          caseId={entry.id}
          access={entry.access}
          search={search}
          onAccessChange={(access) => setAccess("case", index, access)}
          onRemove={() => remove("case", index)}
        />
      ))}
      {(["table", "case"] as const).map((kind) => {
        const { Picker } = RESOURCE_KIND_UI[kind]
        // Mounted only while open, so the editor does not load every table.
        if (pickerKind !== kind) return null
        return (
          <Picker
            key={kind}
            open={pickerKind === kind}
            onOpenChange={(open) => setPickerKind(open ? kind : null)}
            workspaceId={workspaceId}
            isBound={({ id, name }) =>
              kind === "table"
                ? tables.some((table) => table.name === name)
                : cases.some((entry) => entry.id === id)
            }
            onPick={(picked) => {
              if (kind === "table") {
                const added = picked.map(({ name }) => ({
                  name,
                  access: "read" as const,
                }))
                write({
                  tables: [...tables, ...added].slice(0, MAX_SKILL_RESOURCES),
                  cases,
                })
              } else {
                const added = picked.map(({ id }) => ({
                  id,
                  access: "read" as const,
                }))
                const dropped =
                  cases.length + added.length - MAX_SKILL_RESOURCES
                if (dropped > 0) {
                  toast({
                    title: `${dropped} ${dropped === 1 ? "case was" : "cases were"} not added`,
                    description: `A skill can use at most ${MAX_SKILL_RESOURCES} cases.`,
                  })
                }
                write({
                  tables,
                  cases: [...cases, ...added].slice(0, MAX_SKILL_RESOURCES),
                })
              }
            }}
          />
        )
      })}
    </div>
  )
}
