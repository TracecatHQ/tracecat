"use client"

import {
  ActivityIcon,
  ArchiveIcon,
  LibraryIcon,
  PackageIcon,
  ShapesIcon,
} from "lucide-react"
import { useSearchParams } from "next/navigation"
import { type ReactNode, useEffect, useState } from "react"
import type {
  KnowledgeEntity,
  KnowledgeEntryRead,
  KnowledgeKind,
  KnowledgeSignal,
  KnowledgeSource,
  KnowledgeStatus,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { KnowledgeAttackBadges } from "@/components/cases/knowledge-attack-badges"
import { KnowledgeEntryDialog } from "@/components/cases/knowledge-entry-dialog"
import { KnowledgeEntryDrawer } from "@/components/cases/knowledge-entry-drawer"
import { KnowledgeEntryIcon } from "@/components/cases/knowledge-entry-icon"
import {
  KNOWLEDGE_SIGNAL_ICONS,
  KnowledgeSignalLabel,
} from "@/components/cases/knowledge-signal"
import { ConfirmDestructiveDialog } from "@/components/confirm-destructive-dialog"
import {
  ListCount,
  ListLimitSelect,
  ListPagination,
} from "@/components/dashboard/list-controls"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  PAGE_TABLE_CELL_GUTTER_CLASS,
  PageFilterBar,
  PageToolbar,
  TablePage,
} from "@/components/page-toolbar"
import { compactTimeAgo } from "@/components/timestamps"
import { Badge } from "@/components/ui/badge"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { toast } from "@/components/ui/use-toast"
import { ClearFiltersButton } from "@/components/views/saved-view-switcher"
import { useDebounce } from "@/hooks/use-debounce"
import {
  useKnowledgeEntries,
  useKnowledgeEntry,
  useKnowledgeMutations,
} from "@/hooks/use-knowledge"
import { getApiErrorDetail } from "@/lib/errors"
import {
  describeEntities,
  KNOWLEDGE_ENTITY_TYPES,
  KNOWLEDGE_KIND_LABELS,
  KNOWLEDGE_SIGNAL_LABELS,
  KNOWLEDGE_SOURCE_LABELS,
  KNOWLEDGE_STATUS_LABELS,
} from "@/lib/knowledge"
import { EMPTY_VALUE, isKeyOf } from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const FILTER_ICON_CLASS = "size-3.5 text-muted-foreground"
const DEFAULT_LIMIT = 50
const MAX_ROW_TECHNIQUES = 1
const COLUMNS = [
  "Title",
  "Kind",
  "Signal",
  "ATT&CK",
  "Entities",
  "Source",
  "Valid until",
  "Uses",
  "Last used",
]

function filterOptions(labels: Record<string, string>): FilterOption<string>[] {
  return Object.entries(labels).map(([value, label]) => ({ value, label }))
}

/**
 * The API takes one value per filter, so a picker keeps the newest choice, or
 * none when the current one was cleared.
 */
function newestChoice<T extends string>(
  next: string[],
  current: T | null,
  labels: Record<T, string>
): T | null {
  const value = next.find((item) => item !== current)
  return value !== undefined && isKeyOf(labels, value) ? value : null
}

function noMode() {}

/**
 * The workspace's knowledge: read-only built-in entries from the content pack,
 * and custom ones that can be created, edited, archived and deleted.
 */
export function KnowledgeView() {
  const workspaceId = useWorkspaceId()
  const searchParams = useSearchParams()
  const linkedEntryId = searchParams?.get("entry") ?? null
  const [searchQuery, setSearchQuery] = useState("")
  const [debouncedSearch] = useDebounce(searchQuery, 300)
  const [kind, setKind] = useState<KnowledgeKind | null>(null)
  const [signal, setSignal] = useState<KnowledgeSignal | null>(null)
  const [source, setSource] = useState<KnowledgeSource | null>(null)
  const [status, setStatus] = useState<KnowledgeStatus | null>(null)
  const [limit, setLimit] = useState(DEFAULT_LIMIT)
  const [cursors, setCursors] = useState<Array<string | null>>([null])
  const [editing, setEditing] = useState<KnowledgeEntryRead | null>(null)
  const [openEntryId, setOpenEntryId] = useState<string | null>(linkedEntryId)
  const [pendingDelete, setPendingDelete] = useState<KnowledgeEntryRead | null>(
    null
  )

  useEffect(() => {
    if (linkedEntryId) {
      setOpenEntryId(linkedEntryId)
    }
  }, [linkedEntryId])

  const cursor = cursors[cursors.length - 1] ?? null
  const { entriesPage, entriesIsLoading, entriesError } = useKnowledgeEntries({
    workspaceId,
    filters: { search: debouncedSearch, kind, signal, source, status },
    limit,
    cursor,
  })
  const { updateEntry, deleteEntry, isDeleting } =
    useKnowledgeMutations(workspaceId)

  const entries = entriesPage?.items ?? []
  const totalEntries = entriesPage?.total ?? entries.length
  const listedOpenEntry =
    entries.find((entry) => entry.id === openEntryId) ?? null
  const { entry: fetchedOpenEntry, entryError: openEntryError } =
    useKnowledgeEntry({
      workspaceId,
      entryId: openEntryId,
      enabled: !entriesIsLoading && listedOpenEntry === null,
    })
  const openEntry = openEntryId
    ? (listedOpenEntry ?? fetchedOpenEntry ?? null)
    : null

  useEffect(() => {
    if (openEntryError) {
      toast({
        title: "Knowledge entry not found",
        description: "It may have been deleted.",
      })
    }
  }, [openEntryError])

  function resetPage() {
    setCursors([null])
  }

  function clearFilters() {
    setSearchQuery("")
    setKind(null)
    setSignal(null)
    setSource(null)
    setStatus(null)
    resetPage()
  }

  const filters = [
    {
      key: "kind",
      label: "Kind",
      noun: "kinds",
      icon: <ShapesIcon className={FILTER_ICON_CLASS} />,
      options: filterOptions(KNOWLEDGE_KIND_LABELS),
      value: kind ? [kind] : [],
      onChange: (next: string[]) => {
        setKind(newestChoice(next, kind, KNOWLEDGE_KIND_LABELS))
        resetPage()
      },
    },
    {
      key: "signal",
      label: "Signal",
      noun: "signals",
      icon: <ActivityIcon className={FILTER_ICON_CLASS} />,
      options: filterOptions(KNOWLEDGE_SIGNAL_LABELS).map((option) => ({
        ...option,
        ...(isKeyOf(KNOWLEDGE_SIGNAL_ICONS, option.value) &&
          KNOWLEDGE_SIGNAL_ICONS[option.value]),
      })),
      value: signal ? [signal] : [],
      onChange: (next: string[]) => {
        setSignal(newestChoice(next, signal, KNOWLEDGE_SIGNAL_LABELS))
        resetPage()
      },
    },
    {
      key: "source",
      label: "Source",
      noun: "sources",
      icon: <PackageIcon className={FILTER_ICON_CLASS} />,
      options: filterOptions(KNOWLEDGE_SOURCE_LABELS),
      value: source ? [source] : [],
      onChange: (next: string[]) => {
        setSource(newestChoice(next, source, KNOWLEDGE_SOURCE_LABELS))
        resetPage()
      },
    },
    {
      key: "status",
      label: "Status",
      noun: "statuses",
      icon: <ArchiveIcon className={FILTER_ICON_CLASS} />,
      options: filterOptions(KNOWLEDGE_STATUS_LABELS),
      value: status ? [status] : [],
      onChange: (next: string[]) => {
        setStatus(newestChoice(next, status, KNOWLEDGE_STATUS_LABELS))
        resetPage()
      },
    },
  ]
  const filterProperties: CaseFilterProperty[] = filters.map(
    ({ noun: _noun, ...filter }) => ({ kind: "multi", ...filter })
  )
  const hasFilterChips = filters.some((filter) => filter.value.length > 0)
  const hasFilters = searchQuery.trim() !== "" || hasFilterChips

  async function confirmDelete() {
    if (!pendingDelete) {
      return
    }
    try {
      await deleteEntry(pendingDelete.id)
      if (openEntryId === pendingDelete.id) {
        setOpenEntryId(null)
      }
      toast({
        title: "Knowledge entry deleted",
        description: pendingDelete.title,
      })
      setPendingDelete(null)
    } catch (error) {
      toast({
        variant: "destructive",
        title: "Failed to delete",
        description: getApiErrorDetail(error) ?? "Please try again.",
      })
    }
  }

  async function setArchived(entry: KnowledgeEntryRead, archived: boolean) {
    try {
      await updateEntry({
        entryId: entry.id,
        requestBody: { status: archived ? "archived" : "active" },
      })
      toast({
        title: archived
          ? "Knowledge entry archived"
          : "Knowledge entry restored",
        description: entry.title,
      })
    } catch (error) {
      toast({
        variant: "destructive",
        title: archived ? "Failed to archive" : "Failed to restore",
        description: getApiErrorDetail(error) ?? "Please try again.",
      })
    }
  }

  let content: ReactNode
  if (entriesIsLoading) {
    content = <CenteredSpinner />
  } else if (entriesError) {
    content = <AlertNotification level="error" message={entriesError.message} />
  } else if (entries.length === 0) {
    content = (
      <ListEmptyState
        icon={LibraryIcon}
        title={
          hasFilters ? "No knowledge entries found" : "No knowledge entries yet"
        }
        description={
          hasFilters
            ? "No knowledge entries match your criteria."
            : "Create an entry to tell the triage agent what is normal here."
        }
      />
    )
  } else {
    content = (
      <div className="min-h-0 flex-1 overflow-auto">
        <Table>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              {COLUMNS.map((label) => (
                <TableHead
                  key={label}
                  className={cn(
                    "h-9 whitespace-nowrap px-2 text-xs font-medium",
                    PAGE_TABLE_CELL_GUTTER_CLASS
                  )}
                >
                  {label}
                </TableHead>
              ))}
              <TableHead className="h-9 w-10">
                <span className="sr-only">Actions</span>
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {entries.map((entry) => (
              <KnowledgeEntryRow
                key={entry.id}
                entry={entry}
                onOpen={(opened) => setOpenEntryId(opened.id)}
                onEdit={setEditing}
                onArchivedChange={setArchived}
                onDelete={setPendingDelete}
              />
            ))}
          </TableBody>
        </Table>
      </div>
    )
  }

  return (
    <TablePage>
      <PageToolbar
        actions={
          <>
            <ListCount
              count={totalEntries}
              label={totalEntries === 1 ? "entry" : "entries"}
            />
            <ListPagination
              hasPreviousPage={cursors.length > 1}
              hasNextPage={Boolean(entriesPage?.next_cursor)}
              onPreviousPage={() =>
                setCursors((current) => current.slice(0, -1))
              }
              onNextPage={() => {
                const next = entriesPage?.next_cursor
                if (next) {
                  setCursors((current) => [...current, next])
                }
              }}
              isLoading={entriesIsLoading}
            />
          </>
        }
      >
        <ListHeaderSearch
          aria-label="Search workspace knowledge"
          placeholder="Search knowledge entries..."
          value={searchQuery}
          onChange={(event) => {
            setSearchQuery(event.target.value)
            resetPage()
          }}
        />
      </PageToolbar>
      <PageFilterBar
        trailing={
          <>
            {hasFilters && <ClearFiltersButton onClick={clearFilters} />}
            <ListLimitSelect
              value={limit}
              onChange={(next) => {
                setLimit(next)
                resetPage()
              }}
            />
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Knowledge entry filters</legend>
          {filters.map((filter) =>
            filter.value.length > 0 ? (
              <CaseMultiFilterChip
                key={filter.key}
                label={filter.label}
                icon={filter.icon}
                noun={filter.noun}
                options={filter.options}
                value={filter.value}
                onChange={filter.onChange}
                mode="include"
                onModeChange={noMode}
                allowExclude={false}
              />
            ) : null
          )}
          <CaseAddFilterMenu
            properties={filterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>
      <div className="flex min-h-0 flex-1 flex-col">{content}</div>

      <KnowledgeEntryDrawer
        entry={openEntry}
        onOpenChange={(open) => {
          if (!open) {
            setOpenEntryId(null)
          }
        }}
        onEdit={setEditing}
        onDelete={setPendingDelete}
      />
      <KnowledgeEntryDialog
        open={editing !== null}
        onOpenChange={(open) => {
          if (!open) {
            setEditing(null)
          }
        }}
        entry={editing}
      />
      <ConfirmDestructiveDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPendingDelete(null)
          }
        }}
        confirmPhrase={pendingDelete?.slug ?? ""}
        identifier={{ label: "Slug", value: pendingDelete?.slug ?? "" }}
        title="Delete knowledge entry"
        description={`${pendingDelete?.title ?? "This knowledge entry"} will be deleted. Existing case hypotheses keep their evidence.`}
        isPending={isDeleting}
        onConfirm={confirmDelete}
      />
    </TablePage>
  )
}

/** The type of the first entity and how many more there are. */
function EntitiesLabel({ entities }: { entities: readonly KnowledgeEntity[] }) {
  const [first, ...rest] = entities
  if (!first) {
    return EMPTY_VALUE
  }
  return (
    <span className="flex items-center gap-1">
      {KNOWLEDGE_ENTITY_TYPES[first.type].label}
      {rest.length > 0 ? (
        <span className="text-[11px] tabular-nums text-muted-foreground">
          +{rest.length}
        </span>
      ) : null}
    </span>
  )
}

/** Props for a {@link KnowledgeEntryRow}. */
interface KnowledgeEntryRowProps {
  entry: KnowledgeEntryRead
  onOpen: (entry: KnowledgeEntryRead) => void
  onEdit: (entry: KnowledgeEntryRead) => void
  onArchivedChange: (entry: KnowledgeEntryRead, archived: boolean) => void
  onDelete: (entry: KnowledgeEntryRead) => void
}

function KnowledgeEntryRow({
  entry,
  onOpen,
  onEdit,
  onArchivedChange,
  onDelete,
}: KnowledgeEntryRowProps) {
  const canUpdate = useScopeCheck("knowledge:update")
  const canDelete = useScopeCheck("knowledge:delete")
  const isCustom = entry.source === "custom"
  const isArchived = entry.status === "archived"
  const attack = entry.classification?.attack ?? []
  const entities = entry.entities ?? []
  const cellClass = cn(
    "whitespace-nowrap px-2 py-2 text-xs",
    PAGE_TABLE_CELL_GUTTER_CLASS
  )
  return (
    <RowMenuTarget>
      <TableRow
        tabIndex={0}
        aria-label={`Open details for ${entry.title}`}
        className="cursor-pointer focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
        onClick={() => onOpen(entry)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && event.target === event.currentTarget) {
            onOpen(entry)
          }
        }}
      >
        <TableCell className={cn(cellClass, "w-full max-w-0")}>
          <div className="flex min-w-0 items-center gap-2.5">
            <KnowledgeEntryIcon entry={entry} />
            <span
              title={entry.title}
              className={cn(
                "truncate font-medium",
                isArchived && "text-muted-foreground"
              )}
            >
              {entry.title}
            </span>
            {isArchived ? (
              <Badge variant="outline" className="shrink-0 font-normal">
                Archived
              </Badge>
            ) : null}
          </div>
        </TableCell>
        <TableCell className={cellClass}>
          {KNOWLEDGE_KIND_LABELS[entry.kind]}
        </TableCell>
        <TableCell className={cellClass}>
          <KnowledgeSignalLabel signal={entry.signal} />
        </TableCell>
        <TableCell className={cellClass}>
          {attack.length > 0 ? (
            <KnowledgeAttackBadges ids={attack} max={MAX_ROW_TECHNIQUES} />
          ) : (
            EMPTY_VALUE
          )}
        </TableCell>
        <TableCell
          className={cellClass}
          title={describeEntities(entities) || undefined}
        >
          <EntitiesLabel entities={entities} />
        </TableCell>
        <TableCell className={cellClass}>
          {KNOWLEDGE_SOURCE_LABELS[entry.source]}
        </TableCell>
        <TableCell className={cellClass}>
          <ExpiryLabel entry={entry} />
        </TableCell>
        <TableCell
          className={cn(cellClass, "tabular-nums")}
          title="Hypotheses that followed this entry"
        >
          {entry.usage_count || EMPTY_VALUE}
        </TableCell>
        <TableCell
          className={cn(cellClass, "tabular-nums")}
          title={
            entry.last_used_at
              ? new Date(entry.last_used_at).toLocaleString()
              : undefined
          }
        >
          {entry.last_used_at
            ? compactTimeAgo(new Date(entry.last_used_at))
            : EMPTY_VALUE}
        </TableCell>
        <TableCell
          className={cn(cellClass, "w-10 text-right")}
          onClick={(event) => event.stopPropagation()}
        >
          <RowMenu>
            <RowMenuButton label={`Open menu for ${entry.title}`} />
            <RowMenuContent>
              <RowMenuItem onSelect={() => onOpen(entry)}>
                View details
              </RowMenuItem>
              {isCustom && canUpdate ? (
                <>
                  <RowMenuItem onSelect={() => onEdit(entry)}>Edit</RowMenuItem>
                  <RowMenuItem
                    onSelect={() => onArchivedChange(entry, !isArchived)}
                  >
                    {isArchived ? "Restore" : "Archive"}
                  </RowMenuItem>
                </>
              ) : null}
              {isCustom && canDelete ? (
                <RowMenuItem
                  className="text-destructive focus:text-destructive"
                  onSelect={() => onDelete(entry)}
                >
                  Delete
                </RowMenuItem>
              ) : null}
            </RowMenuContent>
          </RowMenu>
        </TableCell>
      </TableRow>
    </RowMenuTarget>
  )
}

function ExpiryLabel({ entry }: { entry: KnowledgeEntryRead }) {
  if (!entry.valid_until) {
    return EMPTY_VALUE
  }
  const date = new Date(entry.valid_until)
  return (
    <span
      title={date.toLocaleString()}
      className={
        entry.expired ? "text-amber-700 dark:text-amber-300" : undefined
      }
    >
      {entry.expired ? "Expired " : null}
      {date.toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
      })}
    </span>
  )
}
