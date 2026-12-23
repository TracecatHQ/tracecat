"use client"

import {
  type ColumnDef,
  getCoreRowModel,
  getPaginationRowModel,
  useReactTable,
} from "@tanstack/react-table"
import {
  ArrowUpIcon,
  CircleDotIcon,
  DiffIcon,
  MoreHorizontalIcon,
  RefreshCcw,
  TagIcon,
  Trash2Icon,
} from "lucide-react"
import { Fragment, useMemo, useState } from "react"
import type {
  GitCommitInfo,
  tracecat__registry__repositories__schemas__RegistryVersionRead,
} from "@/client"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { FilterResetButton } from "@/components/dashboard/list-controls"
import {
  DataTableLimitSelect,
  DataTablePageControls,
} from "@/components/data-table/pagination"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { ListHeaderSearch } from "@/components/list-header-search"
import { Spinner } from "@/components/loading/spinner"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import { shortCommitSha, shortVersion } from "@/components/registry/utils"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import {
  RowMenu,
  RowMenuContent,
  RowMenuItem,
  RowMenuSeparator,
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
import { getRelativeTime } from "@/lib/event-history"

type RegistryVersionRead =
  tracecat__registry__repositories__schemas__RegistryVersionRead

/** One table row: a remote commit, a synced version, or both joined on SHA. */
export type VersionRow = {
  key: string
  commit: GitCommitInfo | null
  version: RegistryVersionRead | null
  isHead: boolean
  isCurrent: boolean
  /** First row of a commit shows the message; extra version rows repeat only the SHA. */
  showCommitDetails: boolean
}

/** Props for {@link OrgRegistryVersionsTable}. */
export interface OrgRegistryVersionsTableProps {
  commitRows: VersionRow[]
  otherRows: VersionRow[]
  canUpdate: boolean
  canDelete: boolean
  canCompare: boolean
  pendingKey: string | null
  mutationInFlight: boolean
  onSyncCommit: (commit: GitCommitInfo) => void
  onPromote: (version: RegistryVersionRead) => void
  onCompare: (version: RegistryVersionRead) => void
  onDelete: (version: RegistryVersionRead) => void
}

const COLUMN_COUNT = 5
const DEFAULT_PAGE_SIZE = 10

type VersionStatusValue = "current" | "synced" | "unsynced"

const VERSION_STATUS_OPTIONS: Array<{
  value: VersionStatusValue
  label: string
}> = [
  { value: "current", label: "Current" },
  { value: "synced", label: "Synced" },
  { value: "unsynced", label: "Unsynced" },
]

function isVersionStatusValue(value: string): value is VersionStatusValue {
  return value === "current" || value === "synced" || value === "unsynced"
}

function getVersionRowStatus(row: VersionRow): VersionStatusValue {
  if (row.isCurrent) {
    return "current"
  }
  return row.version !== null ? "synced" : "unsynced"
}

/**
 * Rendering is custom, so the table only needs row identity for pagination.
 * Columns are declared for TanStack's bookkeeping, never rendered.
 */
const PAGINATION_COLUMNS: ColumnDef<VersionRow>[] = []

/** Commit-driven table of registry versions with per-row actions. */
export function OrgRegistryVersionsTable({
  commitRows,
  otherRows,
  canUpdate,
  canDelete,
  canCompare,
  pendingKey,
  mutationInFlight,
  onSyncCommit,
  onPromote,
  onCompare,
  onDelete,
}: OrgRegistryVersionsTableProps) {
  const [searchQuery, setSearchQuery] = useState("")
  const [statusFilter, setStatusFilter] = useState<
    MultiFilterState<VersionStatusValue>
  >(createEmptyMultiFilter)

  const rowProps = {
    canUpdate,
    canDelete,
    canCompare,
    pendingKey,
    mutationInFlight,
    onSyncCommit,
    onPromote,
    onCompare,
    onDelete,
  }

  const normalizedSearch = searchQuery.trim().toLowerCase()
  const rows = useMemo(() => {
    const allRows = [...commitRows, ...otherRows]
    return allRows.filter((row) => {
      if (!matchesMultiFilter(getVersionRowStatus(row), statusFilter)) {
        return false
      }
      if (!normalizedSearch) {
        return true
      }
      const haystack = [
        row.commit?.sha ?? "",
        row.commit?.message ?? "",
        row.commit?.author ?? "",
        row.version?.version ?? "",
        row.version?.commit_sha ?? "",
      ]
        .join(" ")
        .toLowerCase()
      return haystack.includes(normalizedSearch)
    })
  }, [commitRows, otherRows, normalizedSearch, statusFilter])

  const hasFilterChips = isMultiFilterActive(statusFilter)
  const isFiltered = normalizedSearch.length > 0 || hasFilterChips

  // autoResetPageIndex (default) returns to page 1 whenever `rows` changes
  // identity, e.g. after a sync or delete refetch.
  const table = useReactTable({
    data: rows,
    columns: PAGINATION_COLUMNS,
    getRowId: (row) => row.key,
    getCoreRowModel: getCoreRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    initialState: { pagination: { pageSize: DEFAULT_PAGE_SIZE } },
  })

  const pageRows = table.getRowModel().rows
  const firstOtherIndex = pageRows.findIndex(
    (row) => row.original.commit === null
  )

  return (
    <div className="flex flex-col">
      <PageToolbar
        actions={
          <>
            <DataTablePageControls table={table} />
            <DataTableLimitSelect table={table} />
          </>
        }
      >
        <ListHeaderSearch
          placeholder="Search commits or versions..."
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
        />
      </PageToolbar>
      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          isFiltered ? (
            <FilterResetButton
              onReset={() => {
                setSearchQuery("")
                setStatusFilter(createEmptyMultiFilter())
              }}
            />
          ) : undefined
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Version filters</legend>
          {hasFilterChips ? (
            <CaseMultiFilterChip
              label="Status"
              noun="status"
              icon={
                <CircleDotIcon className="size-3.5 text-muted-foreground" />
              }
              options={VERSION_STATUS_OPTIONS}
              value={statusFilter.values}
              onChange={(values) =>
                setStatusFilter((prev) => ({
                  ...prev,
                  values: values.filter(isVersionStatusValue),
                }))
              }
              mode={statusFilter.mode}
              onModeChange={(mode) =>
                setStatusFilter((prev) => ({ ...prev, mode }))
              }
            />
          ) : null}
          <CaseAddFilterMenu
            properties={
              [
                {
                  kind: "multi",
                  key: "status",
                  label: "Status",
                  icon: (
                    <CircleDotIcon className="size-3.5 text-muted-foreground" />
                  ),
                  options: VERSION_STATUS_OPTIONS,
                  value: statusFilter.values,
                  onChange: (values) =>
                    setStatusFilter((prev) => ({
                      ...prev,
                      values: values.filter(isVersionStatusValue),
                    })),
                },
              ] satisfies CaseFilterProperty[]
            }
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>
      <div className="border-b border-border/50">
        <Table>
          <TableHeader>
            <TableRow className="h-9 hover:bg-transparent">
              <TableHead className="h-9 px-3 text-xs w-[200px]">
                Commit
              </TableHead>
              <TableHead className="h-9 px-3 text-xs">Message</TableHead>
              <TableHead className="h-9 px-3 text-xs w-[110px]">
                Status
              </TableHead>
              <TableHead className="h-9 px-3 text-xs w-[130px]">
                Synced
              </TableHead>
              <TableHead className="h-9 px-3 text-xs w-10">
                <span className="sr-only">Actions</span>
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {pageRows.map((row, index) => (
              <Fragment key={row.id}>
                {index === firstOtherIndex && (
                  <TableRow className="hover:bg-transparent">
                    <TableCell
                      colSpan={COLUMN_COUNT}
                      className="bg-muted/40 px-3 py-1.5 text-xs text-muted-foreground"
                    >
                      Other synced versions
                    </TableCell>
                  </TableRow>
                )}
                <VersionTableRow row={row.original} {...rowProps} />
              </Fragment>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}

interface VersionTableRowProps
  extends Omit<OrgRegistryVersionsTableProps, "commitRows" | "otherRows"> {
  row: VersionRow
}

function VersionTableRow({
  row,
  canUpdate,
  canDelete,
  canCompare,
  pendingKey,
  mutationInFlight,
  onSyncCommit,
  onPromote,
  onCompare,
  onDelete,
}: VersionTableRowProps) {
  const { commit, version } = row
  const isPending = pendingKey === row.key
  const showSync = commit !== null && version === null && canUpdate
  const showPromote = version !== null && !row.isCurrent && canUpdate
  const showCompare = version !== null && canCompare
  const showDelete = version !== null && !row.isCurrent && canDelete
  const hasMenu = showSync || showPromote || showCompare || showDelete
  const suffix = version ? getVersionSuffix(version) : null
  const sha = commit?.sha ?? version?.commit_sha
  const label = sha ? shortCommitSha(sha) : shortVersion(version?.version ?? "")

  return (
    <RowMenuTarget>
      <TableRow>
        <TableCell className="px-3 align-top">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-mono text-xs">{label}</span>
            {row.isHead && row.showCommitDetails && (
              <Badge variant="secondary" className="text-xs">
                HEAD
              </Badge>
            )}
            {row.showCommitDetails &&
              commit?.tags?.map((tag) => (
                <Badge
                  key={tag}
                  variant="outline"
                  className="flex items-center gap-1 text-xs font-normal text-muted-foreground"
                >
                  <TagIcon className="size-2.5" />
                  {tag}
                </Badge>
              ))}
            {suffix && (
              <span className="font-mono text-xs text-muted-foreground">
                {suffix}
              </span>
            )}
          </div>
        </TableCell>
        <TableCell className="px-3 align-top">
          {commit && row.showCommitDetails ? (
            <div className="space-y-0.5">
              <p className="line-clamp-1 text-sm">
                {commit.message.split("\n")[0]}
              </p>
              <p className="text-xs text-muted-foreground">
                {commit.author || "Unknown"} ·{" "}
                {getRelativeTime(new Date(commit.date))}
              </p>
            </div>
          ) : (
            <span className="text-muted-foreground">—</span>
          )}
        </TableCell>
        <TableCell className="px-3 align-top">
          <VersionStatus row={row} />
        </TableCell>
        <TableCell className="px-3 align-top text-sm text-muted-foreground">
          {version ? getRelativeTime(new Date(version.created_at)) : "—"}
        </TableCell>
        <TableCell className="px-3 text-right align-top">
          {hasMenu && (
            <RowMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-7"
                  aria-label="Version actions"
                >
                  {isPending ? (
                    <Spinner className="size-3.5" />
                  ) : (
                    <MoreHorizontalIcon className="size-4" />
                  )}
                </Button>
              </DropdownMenuTrigger>
              <RowMenuContent align="end">
                {showSync && commit && (
                  <RowMenuItem
                    disabled={mutationInFlight}
                    onSelect={() => onSyncCommit(commit)}
                  >
                    <RefreshCcw className="mr-2 size-4" />
                    Sync this commit
                  </RowMenuItem>
                )}
                {showPromote && version && (
                  <RowMenuItem
                    disabled={mutationInFlight}
                    onSelect={() => onPromote(version)}
                  >
                    <ArrowUpIcon className="mr-2 size-4" />
                    Promote
                  </RowMenuItem>
                )}
                {showCompare && version && (
                  <RowMenuItem onSelect={() => onCompare(version)}>
                    <DiffIcon className="mr-2 size-4" />
                    Compare…
                  </RowMenuItem>
                )}
                {showDelete && version && (
                  <>
                    {(showPromote || showCompare) && <RowMenuSeparator />}
                    <RowMenuItem
                      disabled={mutationInFlight}
                      onSelect={() => onDelete(version)}
                      className="text-destructive focus:text-destructive"
                    >
                      <Trash2Icon className="mr-2 size-4" />
                      Delete
                    </RowMenuItem>
                  </>
                )}
              </RowMenuContent>
            </RowMenu>
          )}
        </TableCell>
      </TableRow>
    </RowMenuTarget>
  )
}

function VersionStatus({ row }: { row: VersionRow }) {
  if (row.isCurrent) {
    return <Badge variant="default">Current</Badge>
  }
  if (row.version) {
    return <Badge variant="secondary">Synced</Badge>
  }
  return <span className="text-xs text-muted-foreground">Not synced</span>
}

/** Part of the version name that isn't the bare commit SHA, if any. */
function getVersionSuffix(version: RegistryVersionRead): string | null {
  const { commit_sha: commitSha, version: name } = version
  if (!commitSha || name === commitSha) {
    return null
  }
  if (name.startsWith(commitSha)) {
    return name.slice(commitSha.length)
  }
  return shortVersion(name)
}
