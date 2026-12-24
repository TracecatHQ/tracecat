"use client"

import {
  type ColumnDef,
  type ColumnFiltersState,
  getCoreRowModel,
  getFacetedRowModel,
  getFacetedUniqueValues,
  getFilteredRowModel,
  getSortedRowModel,
  type SortingState,
  type Table as TanstackTable,
  useReactTable,
} from "@tanstack/react-table"
import {
  Check,
  ChevronDown,
  HashIcon,
  ListFilterIcon,
  SlidersHorizontalIcon,
} from "lucide-react"
import { type ReactNode, useState } from "react"
import type {
  AgentChannelBotRead,
  AgentPresetReadMinimal,
  ChannelBotListingFailure,
} from "@/client"
import { AddChannelRouteDialog } from "@/components/agents/external-channels/add-channel-route-dialog"
import {
  AgentGroup,
  BotGroup,
  ChannelRow,
  type ChannelsRowContext,
  columnSpan,
} from "@/components/agents/external-channels/workspace-channels-groups"
import {
  CHANNELS_LAYOUT,
  type ChannelsColumn,
  type ChannelsGroupBy,
  type ChannelTableRow,
  channelBotTitle,
  FACETS,
  groupByAgent,
  groupByBot,
  matchesChannelSearch,
} from "@/components/agents/external-channels/workspace-channels-rows"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import {
  FilterResetButton,
  ListCount,
} from "@/components/dashboard/list-controls"
import { DataTableColumnHeader } from "@/components/data-table"
import {
  matchesTableMultiFilter,
  parseTableMultiFilterValue,
  toTableMultiFilterValue,
} from "@/components/filters/multi-filter"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useSlackUdfChannelBotAuth } from "@/hooks/use-agent-channel-bots"
import { getApiErrorDetail, type TracecatApiError } from "@/lib/errors"
import { cn } from "@/lib/utils"

const GROUP_BY_OPTIONS: ReadonlyArray<[ChannelsGroupBy, string]> = [
  ["bot", "Bot"],
  ["agent", "Agent"],
  ["none", "None"],
]

const COLUMN_TITLES: Record<ChannelsColumn, string> = {
  channel: "Channel",
  agent: "Agent",
  bot: "Bot",
  status: "Status",
}

const COLUMNS: ColumnDef<ChannelTableRow>[] = [
  {
    id: "channel",
    accessorFn: (row) => row.label,
    filterFn: (row, _id, value) =>
      matchesChannelSearch(row.original, String(value ?? "")),
    enableHiding: false,
  },
  {
    id: "bot",
    accessorFn: (row) => row.botTitle,
    enableHiding: false,
  },
  // Facets support include ("is" / "is any of") and exclude ("is not" / "is none of").
  ...FACETS.map(
    ({ column, value }): ColumnDef<ChannelTableRow> => ({
      id: column,
      accessorFn: value,
      filterFn: (row, id, filterValue) =>
        matchesTableMultiFilter(row.getValue(id), filterValue),
      enableSorting: column === "agent" || column === "status",
      enableHiding: false,
    })
  ),
]

/**
 * Every bot's channels, filtered, sorted and grouped in the browser: the rows
 * come from every page of the workspace routes.
 */
export function WorkspaceChannelsTable({
  workspaceId,
  bots,
  rows,
  chatAgents,
  agentName,
  routesLoading,
  routesError,
  routesLoaded,
  listingFailures,
  managingBotId,
  onManage,
}: {
  workspaceId: string
  /** Installed bots, newest first. */
  bots: AgentChannelBotRead[]
  rows: ChannelTableRow[]
  /** Agents a Tracecat channel can be given. */
  chatAgents: AgentPresetReadMinimal[]
  agentName: (id: string) => string
  routesLoading: boolean
  routesError: TracecatApiError | null
  /** A failed refetch keeps the last routes, so only a failed first load hides them. */
  routesLoaded: boolean
  /** Running bots Slack would not list, by bot ID. */
  listingFailures: Map<string, ChannelBotListingFailure>
  managingBotId: string | null
  onManage: (botId: string) => void
}) {
  const [columnFilters, setColumnFilters] = useState<ColumnFiltersState>([])
  const [sorting, setSorting] = useState<SortingState>([])
  const [groupBy, setGroupBy] = useState<ChannelsGroupBy>("bot")
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set())
  const [addingTo, setAddingTo] = useState<AgentChannelBotRead | null>(null)
  const canUpdate = useScopeCheck("agent:update") === true
  const canRead = useScopeCheck("agent:read") === true
  const hasSlackBot = bots.some((bot) => bot.provider === "slack")
  const { slackUdfAuth } = useSlackUdfChannelBotAuth(workspaceId, {
    enabled: canRead && hasSlackBot,
    source: "channel-bots",
  })
  const table = useReactTable({
    data: rows,
    columns: COLUMNS,
    state: { columnFilters, sorting },
    onColumnFiltersChange: setColumnFilters,
    onSortingChange: setSorting,
    getRowId: (row) => row.key,
    getCoreRowModel: getCoreRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFacetedRowModel: getFacetedRowModel(),
    getFacetedUniqueValues: getFacetedUniqueValues(),
  })
  const shown = table.getRowModel().rows.map((row) => row.original)
  const filtering = columnFilters.length > 0
  const search = (table.getColumn("channel")?.getFilterValue() as string) ?? ""
  const channelCountLabel =
    shown.filter((row) => row.kind !== "default").length === 1
      ? "channel"
      : "channels"
  const context: ChannelsRowContext = {
    workspaceId,
    chatAgents,
    canUpdate,
    managingBotId,
    slackUdfBotId: slackUdfAuth?.is_active ? slackUdfAuth.bot_id : null,
    onManage,
  }

  function toggle(key: string): void {
    setCollapsed((previous) => {
      const next = new Set(previous)
      if (next.has(key)) {
        next.delete(key)
      } else {
        next.add(key)
      }
      return next
    })
  }

  let body: ReactNode
  if (groupBy === "bot") {
    body = groupByBot(bots, shown)
      .filter((group) => !filtering || group.rows.length > 0)
      .map(({ bot, rows: groupRows }) => (
        <BotGroup
          key={bot.id}
          bot={bot}
          rows={groupRows}
          allRows={rows.filter((row) => row.bot.id === bot.id)}
          defaultAgentName={agentName(bot.agent_preset_id)}
          open={!collapsed.has(`bot:${bot.id}`)}
          onToggle={() => toggle(`bot:${bot.id}`)}
          filtering={filtering}
          loading={routesLoading}
          unavailable={routesError !== null && !routesLoaded}
          listingFailure={listingFailures.get(bot.id) ?? null}
          onAddChannel={() => setAddingTo(bot)}
          context={context}
        />
      ))
  } else if (groupBy === "agent") {
    body = groupByAgent(shown).map((group) => (
      <AgentGroup
        key={group.agentId}
        agentName={group.agentName}
        rows={group.rows}
        open={!collapsed.has(`agent:${group.agentId}`)}
        onToggle={() => toggle(`agent:${group.agentId}`)}
        context={context}
      />
    ))
  } else {
    body = shown.map((row) => (
      <ChannelRow key={row.key} row={row} groupBy="none" context={context} />
    ))
  }

  const facetProperties: CaseFilterProperty[] = FACETS.map(
    ({ column, title, value }) => {
      const tableColumn = table.getColumn(column)
      const state = parseTableMultiFilterValue(tableColumn?.getFilterValue())
      const options = [...new Set(rows.map(value))]
        .sort()
        .map((option) => ({ label: option, value: option }))
      return {
        kind: "multi",
        key: column,
        label: title,
        icon: <ListFilterIcon className="size-3.5 text-muted-foreground" />,
        options,
        value: state.values,
        onChange: (values) =>
          tableColumn?.setFilterValue(
            toTableMultiFilterValue({ values, mode: state.mode })
          ),
      }
    }
  )

  const hasFacetChips = FACETS.some(
    ({ column }) =>
      parseTableMultiFilterValue(table.getColumn(column)?.getFilterValue())
        .values.length > 0
  )

  return (
    <>
      <PageToolbar
        actions={
          <>
            <ListCount
              count={shown.filter((row) => row.kind !== "default").length}
              label={channelCountLabel}
            />
            <DisplayMenu groupBy={groupBy} onChange={setGroupBy} />
          </>
        }
      >
        <ListHeaderSearch
          placeholder="Search channels..."
          aria-label="Search channels"
          value={search}
          onChange={(event) =>
            table.getColumn("channel")?.setFilterValue(event.target.value)
          }
        />
      </PageToolbar>
      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          filtering ? (
            <FilterResetButton onReset={() => table.resetColumnFilters()} />
          ) : undefined
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Channel filters</legend>
          {FACETS.map(({ column, title, value }) => {
            const tableColumn = table.getColumn(column)
            const state = parseTableMultiFilterValue(
              tableColumn?.getFilterValue()
            )
            if (state.values.length === 0) {
              return null
            }
            const options = [...new Set(rows.map(value))]
              .sort()
              .map((option) => ({ label: option, value: option }))
            return (
              <CaseMultiFilterChip
                key={column}
                label={title}
                noun={title.toLowerCase()}
                icon={
                  <ListFilterIcon className="size-3.5 text-muted-foreground" />
                }
                options={options}
                value={state.values}
                onChange={(values) =>
                  tableColumn?.setFilterValue(
                    toTableMultiFilterValue({ values, mode: state.mode })
                  )
                }
                mode={state.mode}
                onModeChange={(mode) =>
                  tableColumn?.setFilterValue(
                    toTableMultiFilterValue({ values: state.values, mode })
                  )
                }
              />
            )
          })}
          <CaseAddFilterMenu
            properties={facetProperties}
            showLabel={!hasFacetChips}
          />
        </fieldset>
      </PageFilterBar>
      <div className="border-b">
        <Table className="table-fixed text-xs" aria-label="Channels">
          <TableHeader>
            <HeaderRow table={table} groupBy={groupBy} />
          </TableHeader>
          <TableBody>
            {body}
            {filtering && shown.length === 0 ? (
              <TableRow className="hover:bg-transparent">
                <TableCell colSpan={columnSpan(groupBy)} className="p-0">
                  <ListEmptyState
                    icon={HashIcon}
                    title="No channels found"
                    description="Invite a bot to the channel, then add it here."
                  />
                </TableCell>
              </TableRow>
            ) : null}
          </TableBody>
        </Table>
      </div>
      <div className="space-y-1 px-3 py-2">
        {routesError ? (
          <p className="text-xs text-destructive">
            {getApiErrorDetail(routesError) ?? "Failed to load the channels."}
          </p>
        ) : null}
        <p className="text-xs text-muted-foreground">
          Threads already started keep their agent.
        </p>
      </div>
      {addingTo ? (
        <AddChannelRouteDialog
          workspaceId={workspaceId}
          install={addingTo}
          title={channelBotTitle(addingTo)}
          routedIds={
            new Set(
              rows.flatMap((row) =>
                row.bot.id === addingTo.id && row.kind === "routed"
                  ? [row.channel.provider_channel_id]
                  : []
              )
            )
          }
          agents={chatAgents}
          onClose={() => setAddingTo(null)}
        />
      ) : null}
    </>
  )
}

/** Group by as the Display button's menu. */
function DisplayMenu({
  groupBy,
  onChange,
}: {
  groupBy: ChannelsGroupBy
  onChange: (groupBy: ChannelsGroupBy) => void
}) {
  const [open, setOpen] = useState(false)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className={cn(
            "flex h-6 items-center gap-1.5 rounded-md border border-input bg-transparent px-2 text-xs font-medium transition-colors hover:bg-muted/50",
            groupBy !== "bot" && "border-primary/50 bg-primary/5"
          )}
        >
          <SlidersHorizontalIcon className="size-3.5 text-muted-foreground" />
          <span>Display</span>
          <ChevronDown className="size-3 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent className="w-56 p-0 shadow-sm" align="end" sideOffset={4}>
        <div className="space-y-1.5 px-3 py-2.5">
          <p className="text-xs text-muted-foreground">Group by</p>
          <div role="menu" aria-label="Group by" className="space-y-0.5">
            {GROUP_BY_OPTIONS.map(([value, label]) => (
              <button
                key={value}
                type="button"
                role="menuitemradio"
                aria-checked={groupBy === value}
                className="flex h-7 w-full items-center justify-between rounded-sm px-2 text-xs font-medium hover:bg-muted"
                onClick={() => {
                  onChange(value)
                  setOpen(false)
                }}
              >
                {label}
                {groupBy === value ? <Check className="size-3.5" /> : null}
              </button>
            ))}
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}

/** Sortable headers for the grouping's columns. */
function HeaderRow({
  table,
  groupBy,
}: {
  table: TanstackTable<ChannelTableRow>
  groupBy: ChannelsGroupBy
}) {
  const flat = groupBy === "none"
  const widths: Partial<Record<ChannelsColumn, string>> = {
    channel: flat ? "w-[32%]" : "w-[38%]",
    agent: flat ? "w-[20%]" : "w-[24%]",
    bot: flat ? "w-[20%]" : "w-[24%]",
  }
  return (
    <TableRow className="hover:bg-transparent">
      {CHANNELS_LAYOUT[groupBy].map((id) => {
        const column = table.getColumn(id)
        return (
          <TableHead key={id} className={cn("h-9 px-3 text-xs", widths[id])}>
            {column ? (
              <DataTableColumnHeader
                column={column}
                title={COLUMN_TITLES[id]}
              />
            ) : null}
          </TableHead>
        )
      })}
      <TableHead className="h-9 w-[90px] px-3" />
    </TableRow>
  )
}
