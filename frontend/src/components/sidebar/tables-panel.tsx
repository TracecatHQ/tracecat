"use client"

import {
  ChevronRightIcon,
  FolderIcon,
  ListFilterIcon,
  SearchIcon,
  Table2Icon,
  XIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import { useMemo, useState } from "react"
import type { TableFolderRead, TableReadMinimal } from "@/client"
import { TableActions } from "@/components/tables/table-actions"
import { DeleteTableDialog } from "@/components/tables/table-delete-dialog"
import { TableMoveDialog } from "@/components/tables/table-folder-dialogs"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { useLocalStorage } from "@/hooks/use-local-storage"
import { useTableFolders } from "@/hooks/use-table-folders"
import { getSqlTypeConfig } from "@/lib/data-type"
import { useGetTable, useListTables } from "@/lib/hooks"
import { cn } from "@/lib/utils"

/** Sort field for the tables secondary panel. */
export type TablesSortField = "name" | "updated_at" | "created_at"

/** Sort direction for the tables secondary panel. */
export type TablesSortDirection = "asc" | "desc"

/** Folder filter value for the tables secondary panel. */
export type TablesFolderFilter = "all" | "root" | string

const SORT_OPTIONS: { value: TablesSortField; label: string }[] = [
  { value: "name", label: "Name" },
  { value: "updated_at", label: "Updated time" },
  { value: "created_at", label: "Created time" },
]

const DIRECTION_OPTIONS: { value: TablesSortDirection; label: string }[] = [
  { value: "asc", label: "Ascending" },
  { value: "desc", label: "Descending" },
]

function compareTableNames(a: TableReadMinimal, b: TableReadMinimal): number {
  return a.name.localeCompare(b.name, undefined, {
    numeric: true,
    sensitivity: "base",
  })
}

function compareTables(
  a: TableReadMinimal,
  b: TableReadMinimal,
  sortField: TablesSortField,
  sortDirection: TablesSortDirection
): number {
  const direction = sortDirection === "asc" ? 1 : -1
  if (sortField === "name") {
    return compareTableNames(a, b) * direction
  }
  const aTimestamp = Date.parse(a[sortField])
  const bTimestamp = Date.parse(b[sortField])
  if (aTimestamp !== bTimestamp) {
    if (Number.isNaN(aTimestamp) && Number.isNaN(bTimestamp)) return 0
    if (Number.isNaN(aTimestamp)) return 1
    if (Number.isNaN(bTimestamp)) return -1
    return (aTimestamp - bTimestamp) * direction
  }
  return compareTableNames(a, b)
}

function formatColumnCount(count: number): string {
  return `${count} ${count === 1 ? "col" : "cols"}`
}

function formatFolderLabel(folder: TableFolderRead): string {
  const trimmedPath = folder.path.replace(/^\/|\/$/g, "")
  return trimmedPath || folder.name
}

/**
 * Filter and sort menu for the tables secondary panel: optional folder filter,
 * sort column, and sort direction.
 */
export function TablesFilterMenu({
  workspaceId,
  sortField,
  onSortFieldChange,
  sortDirection,
  onSortDirectionChange,
  folderFilter,
  onFolderFilterChange,
}: {
  workspaceId: string
  sortField: TablesSortField
  onSortFieldChange: (field: TablesSortField) => void
  sortDirection: TablesSortDirection
  onSortDirectionChange: (direction: TablesSortDirection) => void
  folderFilter: TablesFolderFilter
  onFolderFilterChange: (folder: TablesFolderFilter) => void
}) {
  const { folders = [] } = useTableFolders(workspaceId)
  const hasNonDefaultSort = sortField !== "name" || sortDirection !== "asc"
  const hasFolderFilter = folderFilter !== "all"
  const hasActiveFilter = hasFolderFilter || hasNonDefaultSort

  const reset = () => {
    onFolderFilterChange("all")
    onSortFieldChange("name")
    onSortDirectionChange("asc")
  }

  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              aria-label="Filter tables"
              className="relative flex size-7 items-center justify-center rounded-md text-sidebar-foreground/70 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring [&>svg]:size-4"
            >
              <ListFilterIcon />
              {hasActiveFilter ? (
                <span
                  aria-hidden="true"
                  className="absolute right-1 top-1 size-1.5 rounded-full bg-primary"
                />
              ) : null}
            </button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent side="bottom">Filter tables</TooltipContent>
      </Tooltip>
      <DropdownMenuContent align="start" className="w-52">
        {folders.length > 0 ? (
          <>
            <DropdownMenuSub>
              <DropdownMenuSubTrigger className="text-xs">
                <FolderIcon
                  aria-hidden="true"
                  className="mr-2 size-3.5 text-muted-foreground"
                />
                Folder
              </DropdownMenuSubTrigger>
              <DropdownMenuSubContent>
                <DropdownMenuRadioGroup
                  value={folderFilter}
                  onValueChange={onFolderFilterChange}
                >
                  <DropdownMenuRadioItem value="all" className="text-xs">
                    All folders
                  </DropdownMenuRadioItem>
                  <DropdownMenuRadioItem value="root" className="text-xs">
                    Unfiled
                  </DropdownMenuRadioItem>
                  {folders.map((folder: TableFolderRead) => (
                    <DropdownMenuRadioItem
                      key={folder.id}
                      value={folder.id}
                      className="text-xs"
                    >
                      {formatFolderLabel(folder)}
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuSubContent>
            </DropdownMenuSub>
            <DropdownMenuSeparator />
          </>
        ) : null}
        <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
          Sort by
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={sortField}
          onValueChange={(next) => {
            if (next === "updated_at" || next === "created_at") {
              onSortFieldChange(next)
            } else {
              onSortFieldChange("name")
            }
          }}
        >
          {SORT_OPTIONS.map((option) => (
            <DropdownMenuRadioItem
              key={option.value}
              value={option.value}
              className="text-xs"
            >
              {option.label}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
          Order
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={sortDirection}
          onValueChange={(next) =>
            onSortDirectionChange(next === "desc" ? "desc" : "asc")
          }
        >
          {DIRECTION_OPTIONS.map((option) => (
            <DropdownMenuRadioItem
              key={option.value}
              value={option.value}
              className="text-xs"
            >
              {option.label}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        {hasActiveFilter ? (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuItem className="text-xs" onSelect={reset}>
              Reset filters
            </DropdownMenuItem>
          </>
        ) : null}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** Filter and sort state for the tables secondary panel, kept per browser. */
export function useTablesPanelState() {
  const [sortField, setSortField] = useLocalStorage<TablesSortField>(
    "tables-panel-sort-field",
    "name"
  )
  const [sortDirection, setSortDirection] =
    useLocalStorage<TablesSortDirection>("tables-panel-sort-direction", "asc")
  const [folderFilter, setFolderFilter] = useState<TablesFolderFilter>("all")
  return {
    sortField,
    setSortField,
    sortDirection,
    setSortDirection,
    folderFilter,
    setFolderFilter,
  }
}

function TableColumnsList({
  workspaceId,
  tableId,
}: {
  workspaceId: string
  tableId: string
}) {
  const { table, tableIsLoading, tableError, refetchTable } = useGetTable({
    tableId,
    workspaceId,
  })

  if (tableIsLoading) {
    return (
      <div className="space-y-1 py-1 pl-7 pr-2" aria-label="Loading columns">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-4/5" />
      </div>
    )
  }

  if (tableError) {
    return (
      <div className="flex items-center justify-between gap-2 py-1 pl-7 pr-2">
        <span className="text-[11px] text-muted-foreground">
          Failed to load columns.
        </span>
        <button
          type="button"
          className="text-[11px] text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
          onClick={() => {
            void refetchTable()
          }}
        >
          Retry
        </button>
      </div>
    )
  }

  if (!table || table.columns.length === 0) {
    return (
      <p className="py-1 pl-7 pr-2 text-[11px] text-muted-foreground">
        No columns
      </p>
    )
  }

  return (
    <ul className="space-y-0.5 py-0.5 pl-7 pr-2">
      {table.columns.map((column) => {
        const config = getSqlTypeConfig(column.type)
        const Icon = config?.icon
        const typeLabel = config?.label ?? column.type
        return (
          <li
            key={column.id}
            className="flex h-6 items-center gap-1.5 rounded-sm px-1 text-xs text-sidebar-foreground/80"
          >
            {Icon ? (
              <Icon
                aria-hidden="true"
                className="size-3 shrink-0 text-muted-foreground"
              />
            ) : null}
            <span className="min-w-0 flex-1 truncate" title={column.name}>
              {column.name}
            </span>
            <span className="ml-auto shrink-0 text-[10px] text-muted-foreground">
              {typeLabel}
            </span>
          </li>
        )
      })}
    </ul>
  )
}

function TableAccordionItem({
  table,
  workspaceId,
  tablesPath,
  isActive,
  isOpen,
  onOpenChange,
  onDeleteClick,
  onMoveClick,
}: {
  table: TableReadMinimal
  workspaceId: string
  tablesPath: string
  isActive: boolean
  isOpen: boolean
  onOpenChange: (open: boolean) => void
  onDeleteClick: (table: TableReadMinimal) => void
  onMoveClick: (table: TableReadMinimal) => void
}) {
  const columnCount = table.column_count
  const columnCountTitle =
    columnCount === undefined
      ? undefined
      : `${columnCount} ${columnCount === 1 ? "column" : "columns"}`

  return (
    <Collapsible open={isOpen} onOpenChange={onOpenChange}>
      <RowMenuTarget>
        <SidebarMenuItem>
          <div
            className={cn(
              "flex h-8 items-center rounded-md transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground",
              isActive &&
                "bg-sidebar-accent font-medium text-sidebar-accent-foreground"
            )}
          >
            <CollapsibleTrigger asChild>
              <button
                type="button"
                aria-label={`Toggle ${table.name} columns`}
                className="flex size-6 shrink-0 items-center justify-center rounded-sm text-sidebar-foreground/60 outline-none transition-colors group-hover/menu-item:text-sidebar-accent-foreground hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring"
              >
                <ChevronRightIcon
                  aria-hidden="true"
                  className={cn(
                    "size-3.5 transition-transform",
                    isOpen && "rotate-90"
                  )}
                />
              </button>
            </CollapsibleTrigger>
            <SidebarMenuButton
              asChild
              isActive={isActive}
              className="min-w-0 flex-1 bg-transparent px-1 text-xs hover:bg-transparent active:bg-transparent data-[active=true]:bg-transparent [&>svg]:size-3.5"
            >
              <Link href={`${tablesPath}/${table.id}`}>
                <Table2Icon className="shrink-0 text-muted-foreground" />
                <span className="truncate">{table.name}</span>
                {columnCount !== undefined ? (
                  <span
                    title={columnCountTitle}
                    className="ml-auto shrink-0 text-[10px] tabular-nums text-muted-foreground"
                  >
                    {formatColumnCount(columnCount)}
                  </span>
                ) : null}
              </Link>
            </SidebarMenuButton>
            <RowMenu>
              <RowMenuButton className="shrink-0 opacity-0 hover:bg-transparent group-hover/menu-item:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100" />
              <RowMenuContent>
                <TableActions
                  table={table}
                  onDeleteClick={onDeleteClick}
                  onMoveClick={onMoveClick}
                />
              </RowMenuContent>
            </RowMenu>
          </div>
          <CollapsibleContent>
            {isOpen ? (
              <TableColumnsList workspaceId={workspaceId} tableId={table.id} />
            ) : null}
          </CollapsibleContent>
        </SidebarMenuItem>
      </RowMenuTarget>
    </Collapsible>
  )
}

/**
 * Workspace tables in the sidebar's secondary panel as a file-viewer-style
 * accordion with search and sort/folder filters. Each table starts collapsed,
 * shows its column count next to the name, and expands to list its columns
 * and their SQL types.
 */
export function TablesPanel({
  workspaceId,
  basePath,
  sortField = "name",
  sortDirection = "asc",
  folderFilter = "all",
}: {
  workspaceId: string
  /** `/workspaces/:workspaceId` */
  basePath: string
  sortField?: TablesSortField
  sortDirection?: TablesSortDirection
  folderFilter?: TablesFolderFilter
}) {
  const pathname = usePathname()
  const tablesPath = `${basePath}/tables`
  const activeTableId = pathname?.startsWith(`${tablesPath}/`)
    ? pathname.slice(tablesPath.length + 1).split("/")[0]
    : undefined
  const { tables, tablesIsLoading, tablesError } = useListTables({
    workspaceId,
  })
  const [searchQuery, setSearchQuery] = useState("")
  const [openTableIds, setOpenTableIds] = useState<Set<string>>(() => new Set())
  const [tableToDelete, setTableToDelete] = useState<TableReadMinimal | null>(
    null
  )
  const [tableToMove, setTableToMove] = useState<TableReadMinimal | null>(null)

  const normalizedQuery = searchQuery.trim().toLowerCase()
  const hasFilters = normalizedQuery.length > 0 || folderFilter !== "all"

  const filteredTables = useMemo(() => {
    if (!tables) return []
    return tables
      .filter((table) => {
        if (
          normalizedQuery &&
          !table.name.toLowerCase().includes(normalizedQuery)
        ) {
          return false
        }
        if (folderFilter === "root") {
          return !table.folder_id
        }
        if (folderFilter !== "all") {
          return table.folder_id === folderFilter
        }
        return true
      })
      .sort((a, b) => compareTables(a, b, sortField, sortDirection))
  }, [tables, normalizedQuery, folderFilter, sortField, sortDirection])

  const setTableOpen = (tableId: string, open: boolean) => {
    setOpenTableIds((prev) => {
      const next = new Set(prev)
      if (open) {
        next.add(tableId)
      } else {
        next.delete(tableId)
      }
      return next
    })
  }

  return (
    <SidebarContent>
      {tableToDelete ? (
        <DeleteTableDialog
          table={tableToDelete}
          open
          onOpenChange={(open) => {
            if (!open) setTableToDelete(null)
          }}
        />
      ) : null}
      {tableToMove ? (
        <TableMoveDialog
          open
          onOpenChange={(open) => {
            if (!open) setTableToMove(null)
          }}
          table={tableToMove}
        />
      ) : null}
      <SidebarGroup className="pb-1 pt-0">
        <SidebarGroupContent>
          <div className="relative flex items-center">
            <SearchIcon
              aria-hidden="true"
              className="pointer-events-none absolute left-2 size-3.5 text-muted-foreground"
            />
            <input
              type="text"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
              placeholder="Search tables..."
              aria-label="Search tables"
              className="h-7 w-full rounded-md border border-sidebar-border bg-background pl-7 pr-7 text-xs text-sidebar-foreground placeholder:text-muted-foreground outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring"
            />
            {searchQuery.length > 0 ? (
              <button
                type="button"
                aria-label="Clear table search"
                onClick={() => setSearchQuery("")}
                className="absolute right-1 flex size-5 items-center justify-center rounded-sm text-muted-foreground outline-none hover:text-sidebar-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring"
              >
                <XIcon aria-hidden="true" className="size-3" />
              </button>
            ) : null}
          </div>
        </SidebarGroupContent>
      </SidebarGroup>
      <SidebarGroup className="pt-0">
        <SidebarGroupContent>
          {tablesIsLoading ? (
            <div className="space-y-1 px-2" aria-label="Loading tables">
              {Array.from({ length: 5 }, (_, index) => (
                <Skeleton key={index} className="h-7 w-full" />
              ))}
            </div>
          ) : null}
          {!tablesIsLoading && tablesError ? (
            <p className="px-2 text-xs text-muted-foreground">
              Failed to load tables.
            </p>
          ) : null}
          {!tablesIsLoading && !tablesError && filteredTables.length === 0 ? (
            <p className="px-2 text-xs text-muted-foreground">
              {hasFilters ? "No tables match these filters." : "No tables yet."}
            </p>
          ) : null}
          <SidebarMenu>
            {filteredTables.map((table) => (
              <TableAccordionItem
                key={table.id}
                table={table}
                workspaceId={workspaceId}
                tablesPath={tablesPath}
                isActive={table.id === activeTableId}
                isOpen={openTableIds.has(table.id)}
                onOpenChange={(open) => setTableOpen(table.id, open)}
                onDeleteClick={setTableToDelete}
                onMoveClick={setTableToMove}
              />
            ))}
          </SidebarMenu>
        </SidebarGroupContent>
      </SidebarGroup>
    </SidebarContent>
  )
}
