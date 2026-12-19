"use client"

import { ChevronRightIcon, Table2Icon } from "lucide-react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import { useMemo, useState } from "react"
import type { TableReadMinimal } from "@/client"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import { getSqlTypeConfig } from "@/lib/data-type"
import { useGetTable, useListTables } from "@/lib/hooks"
import { cn } from "@/lib/utils"

function compareTableNames(a: TableReadMinimal, b: TableReadMinimal): number {
  return a.name.localeCompare(b.name, undefined, {
    numeric: true,
    sensitivity: "base",
  })
}

function formatColumnCount(count: number): string {
  return `${count} ${count === 1 ? "col" : "cols"}`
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
}: {
  table: TableReadMinimal
  workspaceId: string
  tablesPath: string
  isActive: boolean
  isOpen: boolean
  onOpenChange: (open: boolean) => void
}) {
  const columnCount = table.column_count
  const columnCountTitle =
    columnCount === undefined
      ? undefined
      : `${columnCount} ${columnCount === 1 ? "column" : "columns"}`

  return (
    <Collapsible open={isOpen} onOpenChange={onOpenChange}>
      <SidebarMenuItem>
        <div className="flex items-center">
          <CollapsibleTrigger asChild>
            <button
              type="button"
              aria-label={`Toggle ${table.name} columns`}
              className="flex size-6 shrink-0 items-center justify-center rounded-sm text-sidebar-foreground/60 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sidebar-ring"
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
            className="min-w-0 flex-1 text-xs [&>svg]:size-3.5"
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
        </div>
        <CollapsibleContent>
          {isOpen ? (
            <TableColumnsList workspaceId={workspaceId} tableId={table.id} />
          ) : null}
        </CollapsibleContent>
      </SidebarMenuItem>
    </Collapsible>
  )
}

/**
 * Workspace tables in the sidebar's secondary panel as a file-viewer-style
 * accordion. Each table starts collapsed, shows its column count next to the
 * name, and expands to list its columns and their SQL types.
 */
export function TablesPanel({
  workspaceId,
  basePath,
}: {
  workspaceId: string
  /** `/workspaces/:workspaceId` */
  basePath: string
}) {
  const pathname = usePathname()
  const tablesPath = `${basePath}/tables`
  const activeTableId = pathname?.startsWith(`${tablesPath}/`)
    ? pathname.slice(tablesPath.length + 1).split("/")[0]
    : undefined
  const { tables, tablesIsLoading, tablesError } = useListTables({
    workspaceId,
  })
  const [openTableIds, setOpenTableIds] = useState<Set<string>>(() => new Set())

  const sortedTables = useMemo(
    () => (tables ? [...tables].sort(compareTableNames) : []),
    [tables]
  )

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
          {!tablesIsLoading && !tablesError && sortedTables.length === 0 ? (
            <p className="px-2 text-xs text-muted-foreground">No tables yet.</p>
          ) : null}
          <SidebarMenu>
            {sortedTables.map((table) => (
              <TableAccordionItem
                key={table.id}
                table={table}
                workspaceId={workspaceId}
                tablesPath={tablesPath}
                isActive={table.id === activeTableId}
                isOpen={openTableIds.has(table.id)}
                onOpenChange={(open) => setTableOpen(table.id, open)}
              />
            ))}
          </SidebarMenu>
        </SidebarGroupContent>
      </SidebarGroup>
    </SidebarContent>
  )
}
