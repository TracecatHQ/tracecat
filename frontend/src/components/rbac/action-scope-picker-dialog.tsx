"use client"

import { useVirtualizer } from "@tanstack/react-virtual"
import { BoxIcon, ListChecksIcon, SearchIcon } from "lucide-react"
import { useDeferredValue, useMemo, useRef, useState } from "react"
import type { ScopeRead } from "@/client"
import { getIcon } from "@/components/icons"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { getActionScopeGroup, getActionScopeKey } from "@/lib/rbac"
import { cn } from "@/lib/utils"

const HEADER_HEIGHT = 40
const ITEM_HEIGHT = 34

/** Props for the registry action picker. */
export interface ActionScopePickerDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Per-action scopes to choose from; the all-actions wildcard is excluded. */
  actionScopes: ScopeRead[]
  selectedScopeIds: Set<string>
  /** Called on Done with the chosen action scope ids, only if they changed. */
  onDone: (scopeIds: Set<string>) => void
}

interface ActionItem {
  scope: ScopeRead
  key: string
  name: string
}

interface ActionGroup {
  id: string
  items: ActionItem[]
}

type PickerRow =
  | { kind: "header"; group: ActionGroup; visibleIds: string[] }
  | { kind: "item"; item: ActionItem }

type Source =
  | { kind: "all" }
  | { kind: "selected" }
  | { kind: "group"; id: string }

/** Pick registry actions by integration, with search. */
export function ActionScopePickerDialog({
  open,
  onOpenChange,
  ...props
}: ActionScopePickerDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && (
        <DialogContent size="xl" className="max-w-5xl">
          <DialogHeader>
            <DialogTitle>Choose actions</DialogTitle>
            <DialogDescription>
              Pick the registry actions this identity can run.
            </DialogDescription>
          </DialogHeader>
          <PickerContent {...props} onClose={() => onOpenChange(false)} />
        </DialogContent>
      )}
    </Dialog>
  )
}

function groupActionScopes(actionScopes: ScopeRead[]): ActionGroup[] {
  const groups = new Map<string, ActionItem[]>()
  for (const scope of actionScopes) {
    const key = getActionScopeKey(scope)
    const groupId = getActionScopeGroup(scope)
    if (!key || !groupId) continue
    let name = key.startsWith(`${groupId}.`)
      ? key.slice(groupId.length + 1)
      : key
    if (name === "*") name = `Every ${groupId} action`
    const items = groups.get(groupId) ?? []
    items.push({ scope, key, name })
    groups.set(groupId, items)
  }
  return [...groups.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([id, items]) => ({
      id,
      items: items.sort((a, b) => a.key.localeCompare(b.key)),
    }))
}

function PickerContent({
  actionScopes,
  selectedScopeIds,
  onDone,
  onClose,
}: Omit<ActionScopePickerDialogProps, "open" | "onOpenChange"> & {
  onClose: () => void
}) {
  // Done without a change commits nothing, so All (the wildcard) survives a
  // picker that opened empty.
  const [initial] = useState(() => {
    const actionIds = new Set(actionScopes.map((scope) => scope.id))
    return new Set([...selectedScopeIds].filter((id) => actionIds.has(id)))
  })
  const [draft, setDraft] = useState(initial)
  const [query, setQuery] = useState("")
  const [source, setSource] = useState<Source>({ kind: "all" })
  const deferredQuery = useDeferredValue(query.trim().toLowerCase())
  const listRef = useRef<HTMLDivElement>(null)

  const groups = useMemo(() => groupActionScopes(actionScopes), [actionScopes])

  // Only the Selected view filters by the draft, so other views skip
  // rebuilding rows on every toggle.
  const selectedFilter = source.kind === "selected" ? draft : null
  const rows = useMemo(() => {
    const result: PickerRow[] = []
    for (const group of groups) {
      if (source.kind === "group" && source.id !== group.id) continue
      const items = group.items.filter((item) => {
        if (selectedFilter && !selectedFilter.has(item.scope.id)) return false
        return !deferredQuery || item.key.toLowerCase().includes(deferredQuery)
      })
      if (items.length === 0) continue
      result.push({
        kind: "header",
        group,
        visibleIds: items.map((item) => item.scope.id),
      })
      for (const item of items) result.push({ kind: "item", item })
    }
    return result
  }, [groups, source, selectedFilter, deferredQuery])
  const selectedCounts = useMemo(() => {
    const counts = new Map<string, number>()
    for (const group of groups) {
      counts.set(
        group.id,
        group.items.filter((item) => draft.has(item.scope.id)).length
      )
    }
    return counts
  }, [groups, draft])

  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => listRef.current,
    estimateSize: (index) =>
      rows[index].kind === "header" ? HEADER_HEIGHT : ITEM_HEIGHT,
    // Keys tied to content, so a filter that keeps the row count still remeasures.
    getItemKey: (index) => {
      const row = rows[index]
      return row.kind === "header" ? `group:${row.group.id}` : row.item.scope.id
    },
    overscan: 12,
  })

  function setMany(ids: string[], checked: boolean) {
    setDraft((current) => {
      const next = new Set(current)
      for (const id of ids) {
        if (checked) next.add(id)
        else next.delete(id)
      }
      return next
    })
  }

  return (
    <>
      <div className="flex h-11 shrink-0 items-center gap-3 border-b px-4 focus-within:ring-1 focus-within:ring-inset focus-within:ring-ring">
        <SearchIcon className="size-4 text-muted-foreground" />
        <input
          aria-label="Search actions"
          placeholder="Search actions, e.g. okta.list_users"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          className="h-9 min-w-0 flex-1 border-0 bg-transparent text-sm outline-none focus-visible:ring-0"
        />
      </div>
      <div className="flex min-h-0 flex-1">
        <nav
          aria-label="Integrations"
          className="w-64 shrink-0 overflow-y-auto border-r py-2"
        >
          <RailButton
            active={source.kind === "all"}
            onClick={() => setSource({ kind: "all" })}
            icon={<BoxIcon className="size-4 text-muted-foreground" />}
            title="All actions"
            count={String(actionScopes.length)}
          />
          <RailButton
            active={source.kind === "selected"}
            onClick={() => setSource({ kind: "selected" })}
            icon={<ListChecksIcon className="size-4 text-muted-foreground" />}
            title="Selected"
            count={String(draft.size)}
          />
          <p className="px-4 pb-1 pt-3 text-xs text-muted-foreground">
            Integrations
          </p>
          {groups.map((group) => {
            const selected = selectedCounts.get(group.id) ?? 0
            return (
              <RailButton
                key={group.id}
                active={source.kind === "group" && source.id === group.id}
                onClick={() => setSource({ kind: "group", id: group.id })}
                icon={getIcon(group.id, { inline: true, className: "size-4" })}
                title={group.id}
                count={
                  selected > 0
                    ? `${selected}/${group.items.length}`
                    : String(group.items.length)
                }
              />
            )
          })}
        </nav>
        <div ref={listRef} className="min-w-0 flex-1 overflow-y-auto">
          {rows.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">
              No actions match.
            </p>
          ) : (
            <div
              className="relative w-full"
              style={{ height: virtualizer.getTotalSize() }}
            >
              {virtualizer.getVirtualItems().map((virtualRow) => {
                const row = rows[virtualRow.index]
                return (
                  <div
                    key={virtualRow.key}
                    className="absolute left-0 top-0 w-full"
                    style={{
                      height: virtualRow.size,
                      transform: `translateY(${virtualRow.start}px)`,
                    }}
                  >
                    {row.kind === "header" ? (
                      <GroupHeader
                        group={row.group}
                        visibleIds={row.visibleIds}
                        groupSelected={selectedCounts.get(row.group.id) ?? 0}
                        draft={draft}
                        onToggleAll={setMany}
                      />
                    ) : (
                      <ActionRow
                        item={row.item}
                        checked={draft.has(row.item.scope.id)}
                        onToggle={(checked) =>
                          setMany([row.item.scope.id], checked)
                        }
                      />
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      </div>
      <DialogFooter className="justify-start sm:justify-start">
        <span className="text-xs">{draft.size} actions selected</span>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="text-muted-foreground"
          disabled={draft.size === 0}
          onClick={() => setDraft(new Set())}
        >
          Clear
        </Button>
        <Button
          type="button"
          size="sm"
          className="ml-auto"
          onClick={() => {
            const changed =
              draft.size !== initial.size ||
              [...draft].some((id) => !initial.has(id))
            if (changed) onDone(draft)
            onClose()
          }}
        >
          Done
        </Button>
      </DialogFooter>
    </>
  )
}

function RailButton({
  active,
  onClick,
  icon,
  title,
  count,
}: {
  active: boolean
  onClick: () => void
  icon: React.ReactNode
  title: string
  count: string
}) {
  return (
    <button
      type="button"
      aria-current={active ? "true" : undefined}
      onClick={onClick}
      className={cn(
        "flex h-8 w-full items-center gap-2 px-4 text-left text-sm hover:bg-muted/50",
        active && "bg-muted"
      )}
    >
      {icon}
      <span className="min-w-0 flex-1 truncate">{title}</span>
      <span className="text-xs text-muted-foreground">{count}</span>
    </button>
  )
}

function GroupHeader({
  group,
  draft,
  visibleIds,
  groupSelected,
  onToggleAll,
}: {
  group: ActionGroup
  /** Rows shown under the current filter; select all never reaches hidden ones. */
  visibleIds: string[]
  groupSelected: number
  draft: Set<string>
  onToggleAll: (ids: string[], checked: boolean) => void
}) {
  const selected = visibleIds.filter((id) => draft.has(id)).length
  const allSelected = selected === visibleIds.length
  let checkedState: boolean | "indeterminate" = allSelected
  if (!allSelected && selected > 0) checkedState = "indeterminate"
  return (
    <div className="flex h-10 items-center gap-3 border-b bg-muted/30 px-4 text-xs">
      <Checkbox
        aria-label={`All ${group.id} actions`}
        checked={checkedState}
        onCheckedChange={() => onToggleAll(visibleIds, !allSelected)}
      />
      {getIcon(group.id, { inline: true, className: "size-4" })}
      <span className="truncate font-mono font-medium">{group.id}</span>
      <span className="ml-auto shrink-0 text-muted-foreground">
        {groupSelected} of {group.items.length}
      </span>
    </div>
  )
}

function ActionRow({
  item,
  checked,
  onToggle,
}: {
  item: ActionItem
  checked: boolean
  onToggle: (checked: boolean) => void
}) {
  return (
    <label className="flex h-[34px] cursor-pointer items-center gap-3 border-b border-border/40 pl-11 pr-4 text-xs hover:bg-muted/40">
      <Checkbox
        checked={checked}
        onCheckedChange={(value) => onToggle(value === true)}
      />
      <span className="w-60 shrink-0 truncate font-mono">{item.name}</span>
      <span className="min-w-0 truncate font-mono text-[11px] text-muted-foreground">
        {item.key}
      </span>
    </label>
  )
}
