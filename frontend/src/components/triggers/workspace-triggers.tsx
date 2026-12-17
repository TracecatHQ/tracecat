"use client"

import {
  ArrowDownIcon,
  ArrowUpDownIcon,
  ArrowUpIcon,
  CircleDotIcon,
  ClipboardListIcon,
  MousePointerClickIcon,
  TriangleAlertIcon,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"
import Link from "next/link"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useEffect, useMemo, useState } from "react"
import type {
  FormReadMinimal,
  LockedTriggerCount,
  TriggerBindingRead,
  TriggerKindCount,
  TriggerRead,
  TriggerStatus,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { FilterResetButton } from "@/components/dashboard/list-controls"
import {
  ExtensionBannersSlot,
  findExtensionTargetType,
  findExtensionTriggerKind,
  getWorkspaceTriggersViews,
} from "@/components/extensions/extension-slots"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import {
  FormsLockedNote,
  FormTriggerRows,
  useFormTriggers,
} from "@/components/triggers/form-trigger-rows"
import { describeTriggerError } from "@/components/triggers/trigger-errors"
import type { ShownTriggerKind } from "@/components/triggers/trigger-kind-types"
import {
  getTriggerKind,
  isShownTriggerKind,
  TRIGGER_KINDS,
} from "@/components/triggers/trigger-kinds"
import { TriggerStatusLabel } from "@/components/triggers/trigger-status"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import { useDebounce } from "@/hooks/use-debounce"
import { useEntitlements } from "@/hooks/use-entitlements"
import {
  type TriggerListFilters,
  type TriggerOrderBy,
  type TriggerSortDirection,
  useTriggers,
} from "@/hooks/use-triggers"
import { useWorkflowManager } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { workflowUuidToShortId } from "@/lib/workflow-ids"
import { useWorkspaceId } from "@/providers/workspace-id"

const MAX_TARGETS_SHOWN = 3
const SEARCH_DEBOUNCE_MS = 300
/** `GET /triggers` refuses a longer `search`. */
const TRIGGER_SEARCH_MAX_LENGTH = 255

/** A kind tab: a trigger kind, or forms, which come from the Forms list. */
type KindTab = ShownTriggerKind | "form"
type ListTab = KindTab | "all" | (string & {})

/** Tabs in display order; a kind shows only when the workspace has one. */
const KIND_TABS: readonly KindTab[] = [
  "schedule",
  "webhook",
  "case_trigger",
  "object_storage",
  "table",
  "form",
]

const STATUS_OPTIONS: FilterOption<TriggerStatus>[] = [
  {
    value: "online",
    label: "Online",
    icon: CircleDotIcon,
    iconClassName: "text-emerald-500",
  },
  {
    value: "offline",
    label: "Offline",
    icon: CircleDotIcon,
    iconClassName: "text-muted-foreground",
  },
]

/** The list's sort: a column and direction, or null for newest first. */
interface ListSort {
  orderBy: TriggerOrderBy
  sort: TriggerSortDirection
}

const SORTABLE: readonly TriggerOrderBy[] = ["name", "kind", "status"]

/** `?order_by=&sort=`; anything else is newest first. */
function parseSort(params: URLSearchParams | null): ListSort | null {
  const orderBy = params?.get("order_by") ?? null
  if (!(SORTABLE as readonly (string | null)[]).includes(orderBy)) {
    return null
  }
  return {
    orderBy: orderBy as TriggerOrderBy,
    sort: params?.get("sort") === "desc" ? "desc" : "asc",
  }
}

/** A header click: ascending, then descending, then back to newest first. */
function nextSort(current: ListSort | null, column: TriggerOrderBy) {
  if (current?.orderBy !== column) {
    return { orderBy: column, sort: "asc" } as const
  }
  return current.sort === "asc"
    ? ({ orderBy: column, sort: "desc" } as const)
    : null
}

/**
 * Forms under the list's sort. They come from their own request and follow
 * the trigger rows, sorted among themselves by the same field: title
 * ignoring case (compared here, so punctuation may order differently from
 * the database's collation), status by value, ties in their own order. They
 * are all one kind, so a Kind sort leaves them as they are.
 */
function sortForms(
  forms: FormReadMinimal[],
  listSort: ListSort | null
): FormReadMinimal[] {
  if (listSort === null || listSort.orderBy === "kind") {
    return forms
  }
  const key = (form: FormReadMinimal) =>
    listSort.orderBy === "name" ? form.title.toLowerCase() : form.status
  const sign = listSort.sort === "asc" ? 1 : -1
  return [...forms].sort((a, b) => {
    const [x, y] = [key(a), key(b)]
    if (x === y) {
      return 0
    }
    return x < y ? -sign : sign
  })
}

/** A Target filter value: `workflow:<short ID>` or `agent:<preset ID>`. */
type TargetValue = `workflow:${string}` | `agent:${string}`

function isKindTab(value: string | null): value is KindTab {
  return value !== null && (KIND_TABS as readonly string[]).includes(value)
}

function kindTabLabel(tab: KindTab): string {
  return tab === "form" ? "Form" : TRIGGER_KINDS[tab].label
}

function KindTabIcon({ tab, className }: { tab: KindTab; className: string }) {
  const Icon = tab === "form" ? ClipboardListIcon : TRIGGER_KINDS[tab].icon
  return <Icon className={className} />
}

/**
 * The tab row's entries: each kind the workspace has. `formCount` is null
 * when the forms couldn't be read: then the Form tab stays only if it is the
 * one asked for, so it can show the error, and has no count.
 */
function visibleKindTabs(
  counts: TriggerKindCount[],
  formCount: number | null,
  requested: KindTab | null
): { tab: KindTab; count?: number }[] {
  const byKind = new Map(counts.map(({ kind, count }) => [kind, count]))
  return KIND_TABS.flatMap((tab): { tab: KindTab; count?: number }[] => {
    if (tab === "form" && formCount === null) {
      return requested === "form" ? [{ tab }] : []
    }
    const count = tab === "form" ? (formCount ?? 0) : (byKind.get(tab) ?? 0)
    return count > 0 ? [{ tab, count }] : []
  })
}

/** The forms a filter row keeps; forms are filtered here, not by the API. */
function filterForms(
  forms: FormReadMinimal[],
  {
    search,
    status,
    target,
  }: { search: string; status?: TriggerStatus; target?: TargetValue }
): FormReadMinimal[] {
  const needle = search.toLowerCase()
  return forms.filter((form) => {
    if (needle && !form.title.toLowerCase().includes(needle)) {
      return false
    }
    if (status && form.status !== status) {
      return false
    }
    if (target === undefined) {
      return true
    }
    // A form starts one workflow, never an agent.
    return (
      target.startsWith("workflow:") &&
      form.workflow_id != null &&
      `workflow:${workflowUuidToShortId(form.workflow_id)}` === target
    )
  })
}

function targetFilters(
  target: TargetValue | undefined
): Pick<TriggerListFilters, "workflowId" | "agentPresetId"> {
  if (target?.startsWith("workflow:")) {
    return { workflowId: target.slice("workflow:".length) }
  }
  if (target?.startsWith("agent:")) {
    return { agentPresetId: target.slice("agent:".length) }
  }
  return {}
}

/**
 * Every trigger in the workspace, with its kind, source, targets and status.
 * A tab per kind the workspace has (`?kind=`), and Search, Status and Target
 * filters that apply inside whichever tab is open.
 */
export function WorkspaceTriggers() {
  const workspaceId = useWorkspaceId()
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const canCreate = useScopeCheck("trigger:create")
  const { hasEntitlement } = useEntitlements()
  // `hasEntitlement` is false while loading or on error, so gated views stay
  // hidden until the plan is known, and `?kind=` for one falls back to All.
  const extraViews = getWorkspaceTriggersViews({ workspaceId }).filter(
    (view) => !view.entitlement || hasEntitlement(view.entitlement)
  )
  const kindParam = searchParams?.get("kind") ?? null
  const activeExtraView =
    kindParam !== null
      ? extraViews.find((view) => view.id === kindParam)
      : undefined
  const requested =
    activeExtraView === undefined && isKindTab(kindParam) ? kindParam : null
  const listSort = parseSort(searchParams)

  const [searchInput, setSearchInput] = useState("")
  const [search] = useDebounce(searchInput.trim(), SEARCH_DEBOUNCE_MS)
  const [statusFilter, setStatusFilter] = useState<
    MultiFilterState<TriggerStatus>
  >(createEmptyMultiFilter)
  const [targetFilter, setTargetFilter] = useState<
    MultiFilterState<TargetValue>
  >(createEmptyMultiFilter)
  const status =
    statusFilter.mode === "include" && statusFilter.values.length === 1
      ? statusFilter.values[0]
      : undefined
  const target =
    targetFilter.mode === "include" && targetFilter.values.length === 1
      ? targetFilter.values[0]
      : undefined
  const hasFilterChips =
    isMultiFilterActive(statusFilter) || isMultiFilterActive(targetFilter)
  const filtered = Boolean(search || hasFilterChips)

  const forms = useFormTriggers(workspaceId)
  // The Form tab lists forms only; it reads the list as All does, for counts.
  const queryKind =
    requested !== null && requested !== "form" ? requested : undefined
  const {
    triggers,
    locked,
    counts,
    isLoading,
    isPlaceholderData,
    error,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useTriggers(workspaceId, {
    filters: {
      kind: queryKind,
      status,
      search,
      ...targetFilters(target),
      orderBy: listSort?.orderBy,
      sort: listSort?.sort,
    },
  })
  const targetOptions = useTargetOptions(workspaceId)

  // Counts ignore the filters, so tabs never come and go while filtering.
  const kindTabs = visibleKindTabs(
    counts ?? [],
    forms.error ? null : forms.forms.length,
    requested
  )
  const showKindTabs = kindTabs.length >= 2
  const showTabs = showKindTabs || extraViews.length > 0
  const countsKnown = counts !== undefined && !forms.isLoading
  const requestedShown =
    requested !== null &&
    showKindTabs &&
    kindTabs.some((t) => t.tab === requested)
  // An unknown, empty or hidden kind opens All.
  const redirecting = requested !== null && countsKnown && !requestedShown
  let tab: ListTab = "all"
  if (activeExtraView) {
    tab = activeExtraView.id
  } else if (requestedShown && requested !== null) {
    tab = requested
  }

  useEffect(() => {
    if (redirecting) {
      // Only the kind goes; the sort stays.
      const params = new URLSearchParams(searchParams?.toString())
      params.delete("kind")
      const query = params.toString()
      router.replace(query ? `${pathname}?${query}` : (pathname ?? ""))
    }
  }, [redirecting, router, pathname, searchParams])

  // Tabs and sort share the URL; each change keeps the other's params.
  function replaceParams(update: (params: URLSearchParams) => void) {
    const params = new URLSearchParams(searchParams?.toString())
    update(params)
    const query = params.toString()
    router.replace(query ? `${pathname}?${query}` : (pathname ?? ""), {
      scroll: false,
    })
  }

  function selectTab(next: string) {
    replaceParams((params) => {
      if (next === "all") {
        params.delete("kind")
      } else {
        params.set("kind", next)
      }
    })
  }

  function sortBy(column: TriggerOrderBy) {
    const next = nextSort(listSort, column)
    replaceParams((params) => {
      if (next === null) {
        params.delete("order_by")
        params.delete("sort")
      } else {
        params.set("order_by", next.orderBy)
        params.set("sort", next.sort)
      }
    })
  }

  function clearFilters() {
    setSearchInput("")
    setStatusFilter(createEmptyMultiFilter())
    setTargetFilter(createEmptyMultiFilter())
  }

  const shownForms =
    tab === "all" || tab === "form"
      ? sortForms(
          filterForms(forms.forms, {
            search,
            status: undefined,
            target: undefined,
          }).filter((form) => {
            const formStatus: TriggerStatus =
              form.status === "online" ? "online" : "offline"
            const formTargets: TargetValue[] = form.workflow_id
              ? [`workflow:${form.workflow_id}`]
              : []
            return (
              matchesMultiFilter(formStatus, statusFilter) &&
              matchesMultiFilter(formTargets, targetFilter)
            )
          }),
          listSort
        )
      : []
  const shownTriggers =
    tab === "form"
      ? []
      : triggers.filter((trigger) => {
          const triggerTargets: TargetValue[] = trigger.bindings.flatMap(
            (binding): TargetValue[] => {
              if (binding.target_type === "workflow" && binding.target_id) {
                return [`workflow:${binding.target_id}`]
              }
              if (binding.target_type === "agent" && binding.target_id) {
                return [`agent:${binding.target_id}`]
              }
              return []
            }
          )
          return (
            matchesMultiFilter(trigger.status, statusFilter) &&
            matchesMultiFilter(triggerTargets, targetFilter)
          )
        })
  // A tab opened from another kind's tab keeps only the counts while its
  // own rows load (see `useTriggers`): show the spinner, not an empty list.
  // Within a tab, a filter change keeps its rows.
  const kindTabLoading =
    tab !== "form" && isPlaceholderData && triggers.length === 0
  const showFormsError = (tab === "all" || tab === "form") && forms.error
  const noRows = shownTriggers.length === 0 && shownForms.length === 0
  const shownCount = shownTriggers.length + shownForms.length
  // More pages are loaded on demand, so the count is a lower bound until then.
  const hasMoreTriggers = hasNextPage && tab !== "form"
  // Nothing listed with no filter on: the workspace has no triggers yet.
  const workspaceEmpty =
    tab === "all" &&
    !filtered &&
    triggers.length === 0 &&
    !hasNextPage &&
    forms.forms.length === 0 &&
    !forms.isLoading

  let body: React.ReactNode
  if (
    redirecting ||
    isLoading ||
    kindTabLoading ||
    (shownTriggers.length === 0 && forms.isLoading)
  ) {
    body = <CenteredSpinner />
  } else if (error && noRows && tab !== "form") {
    body = (
      <p className="p-6 text-xs text-destructive">
        Couldn't load triggers. {describeTriggerError(error)}
        {forms.error ? " Couldn't load forms." : ""}
      </p>
    )
  } else if (workspaceEmpty && !filtered && !forms.error) {
    body = (
      <div className="flex h-full p-6">
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <ZapIcon className="size-5 text-muted-foreground/60" />
            </EmptyMedia>
            <EmptyTitle>No triggers yet</EmptyTitle>
            <EmptyDescription>
              {canCreate === true
                ? "Create a trigger to start workflows and agents automatically."
                : "Triggers start workflows and agents automatically."}
            </EmptyDescription>
          </EmptyHeader>
          <LockedTriggersNote locked={locked} />
          <FormsLockedNote locked={forms.locked} />
        </Empty>
      </div>
    )
  } else {
    const kindColumn = tab === "all"
    const sourceColumn = kindColumn ? "Source" : sourceColumnOf(tab)
    body = (
      <div className="divide-y">
        {tab === "all" && (locked.length > 0 || forms.locked) ? (
          <div className="px-4 py-2">
            <LockedTriggersNote locked={locked} />
            <FormsLockedNote locked={forms.locked} />
          </div>
        ) : null}
        <div className="flex h-9 items-center gap-3 pl-3 pr-4 text-xs text-muted-foreground">
          <span className="w-7 shrink-0" />
          <SortableHead
            label="Name"
            column="name"
            listSort={listSort}
            onSort={sortBy}
            className="w-[220px]"
          />
          {kindColumn ? (
            <SortableHead
              label="Kind"
              column="kind"
              listSort={listSort}
              onSort={sortBy}
              className="w-[120px]"
            />
          ) : null}
          {/* Source and Targets are read per page, so the API can't sort them. */}
          <span
            className={cn("shrink-0", kindColumn ? "w-[220px]" : "w-[300px]")}
          >
            {sourceColumn}
          </span>
          <span className="min-w-0 flex-1">Targets</span>
          <SortableHead
            label="Status"
            column="status"
            listSort={listSort}
            onSort={sortBy}
            className="w-16"
          />
        </div>
        {shownTriggers.map((trigger) => (
          <TriggerRow
            key={trigger.id}
            workspaceId={workspaceId}
            trigger={trigger}
            kindColumn={kindColumn}
          />
        ))}
        {error && tab !== "form" ? (
          <p className="px-4 py-2 text-xs text-destructive">
            Couldn't load all triggers. {describeTriggerError(error)}
          </p>
        ) : null}
        {hasNextPage && tab !== "form" ? (
          <div className="px-4 py-2">
            <Button
              variant="ghost"
              size="sm"
              className="h-7 text-xs"
              disabled={isFetchingNextPage}
              onClick={() => fetchNextPage()}
            >
              {isFetchingNextPage ? "Loading…" : "Load more"}
            </Button>
          </div>
        ) : null}
        <FormTriggerRows
          workspaceId={workspaceId}
          forms={shownForms}
          error={showFormsError ? forms.error : null}
          kindColumn={kindColumn}
        />
        {noRows &&
        !(tab !== "form" && (hasNextPage || error)) &&
        !showFormsError ? (
          <ListEmptyState
            icon={ZapIcon}
            title={filtered ? "No triggers found" : "No triggers here"}
            description={
              filtered
                ? "No triggers found matching your criteria."
                : "No triggers of this kind in the workspace."
            }
          >
            {filtered ? (
              <Button
                variant="outline"
                size="sm"
                className="h-7"
                onClick={clearFilters}
              >
                Clear filters
              </Button>
            ) : null}
          </ListEmptyState>
        ) : null}
      </div>
    )
  }

  const allCount =
    (counts ?? []).reduce((sum, { count }) => sum + count, 0) +
    forms.forms.length

  return (
    <div className="flex size-full flex-col overflow-hidden">
      <ExtensionBannersSlot
        placement="workspace-triggers"
        context={{ workspaceId }}
      />
      {showTabs ? (
        <Tabs value={tab} onValueChange={selectTab}>
          <TabsList
            aria-label="Trigger kinds"
            className="flex h-10 w-full shrink-0 items-stretch justify-start gap-0.5 overflow-x-auto overflow-y-hidden rounded-none border-b bg-transparent p-0 px-2"
          >
            <KindTab value="all" label="All" count={allCount} />
            {showKindTabs
              ? kindTabs.map(({ tab: kindTab, count }) => (
                  <KindTab
                    key={kindTab}
                    value={kindTab}
                    label={kindTabLabel(kindTab)}
                    count={count}
                    icon={
                      <KindTabIcon
                        tab={kindTab}
                        className="size-3.5 text-muted-foreground"
                      />
                    }
                  />
                ))
              : null}
            {extraViews.map((view) => {
              const ViewIcon = view.icon
              return (
                <KindTab
                  key={view.id}
                  value={view.id}
                  label={view.label}
                  icon={
                    ViewIcon ? (
                      <ViewIcon className="size-3.5 text-muted-foreground" />
                    ) : undefined
                  }
                />
              )
            })}
          </TabsList>
        </Tabs>
      ) : null}
      {activeExtraView ? (
        <div className="min-h-0 flex-1 overflow-auto">
          <activeExtraView.Component workspaceId={workspaceId} />
        </div>
      ) : (
        <>
          <PageToolbar
            actions={
              <span className="whitespace-nowrap text-xs text-muted-foreground">
                {shownCount}
                {hasMoreTriggers ? "+" : ""}{" "}
                {shownCount === 1 ? "trigger" : "triggers"}
              </span>
            }
          >
            <ListHeaderSearch
              placeholder="Search triggers..."
              // The API's limit; a longer search would only be refused.
              maxLength={TRIGGER_SEARCH_MAX_LENGTH}
              aria-label="Search triggers"
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
            />
          </PageToolbar>
          <PageFilterBar
            className="flex-nowrap items-start"
            trailing={
              filtered ? (
                <FilterResetButton onReset={clearFilters} />
              ) : undefined
            }
          >
            <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
              <legend className="sr-only">Trigger filters</legend>
              {isMultiFilterActive(statusFilter) ? (
                <CaseMultiFilterChip
                  label="Status"
                  noun="status"
                  icon={
                    <CircleDotIcon className="size-3.5 text-muted-foreground" />
                  }
                  options={STATUS_OPTIONS}
                  value={statusFilter.values}
                  onChange={(values) =>
                    setStatusFilter((prev) => ({
                      ...prev,
                      values: values.filter(
                        (v): v is TriggerStatus =>
                          v === "online" || v === "offline"
                      ),
                    }))
                  }
                  mode={statusFilter.mode}
                  onModeChange={(mode) =>
                    setStatusFilter((prev) => ({ ...prev, mode }))
                  }
                />
              ) : null}
              {isMultiFilterActive(targetFilter) ? (
                <CaseMultiFilterChip
                  label="Target"
                  noun="target"
                  icon={
                    <WorkflowIcon className="size-3.5 text-muted-foreground" />
                  }
                  options={targetOptions}
                  value={targetFilter.values}
                  onChange={(values) =>
                    setTargetFilter((prev) => ({
                      ...prev,
                      values: values.filter(
                        (v): v is TargetValue =>
                          v.startsWith("workflow:") || v.startsWith("agent:")
                      ),
                    }))
                  }
                  mode={targetFilter.mode}
                  onModeChange={(mode) =>
                    setTargetFilter((prev) => ({ ...prev, mode }))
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
                      options: STATUS_OPTIONS,
                      value: statusFilter.values,
                      onChange: (values) =>
                        setStatusFilter((prev) => ({
                          ...prev,
                          values: values.filter(
                            (v): v is TriggerStatus =>
                              v === "online" || v === "offline"
                          ),
                        })),
                    },
                    {
                      kind: "multi",
                      key: "target",
                      label: "Target",
                      icon: (
                        <WorkflowIcon className="size-3.5 text-muted-foreground" />
                      ),
                      options: targetOptions,
                      value: targetFilter.values,
                      onChange: (values) =>
                        setTargetFilter((prev) => ({
                          ...prev,
                          values: values.filter(
                            (v): v is TargetValue =>
                              v.startsWith("workflow:") ||
                              v.startsWith("agent:")
                          ),
                        })),
                    },
                  ] satisfies CaseFilterProperty[]
                }
                showLabel={!hasFilterChips}
              />
            </fieldset>
          </PageFilterBar>
          <div className="min-h-0 flex-1 overflow-auto">{body}</div>
        </>
      )}
    </div>
  )
}

function sourceColumnOf(tab: ListTab): string {
  return isShownTriggerKind(tab) ? TRIGGER_KINDS[tab].sourceColumn : "Source"
}

/** The workspace's workflows and agents, for the Target filter. */
function useTargetOptions(workspaceId: string): FilterOption<TargetValue>[] {
  const canReadWorkflows = useScopeCheck("workflow:read") === true
  const canReadAgents = useScopeCheck("agent:read") === true
  const { workflows } = useWorkflowManager(undefined, {
    listEnabled: canReadWorkflows,
  })
  const { presets } = useAgentPresets(workspaceId, { enabled: canReadAgents })
  return useMemo(
    () => [
      ...(canReadWorkflows ? (workflows ?? []) : []).map(
        (workflow): FilterOption<TargetValue> => ({
          value: `workflow:${workflowUuidToShortId(workflow.id)}`,
          label: workflow.title,
          icon: WorkflowIcon,
          iconClassName: "text-muted-foreground",
        })
      ),
      ...(canReadAgents ? (presets ?? []) : []).map(
        (preset): FilterOption<TargetValue> => ({
          value: `agent:${preset.id}`,
          label: preset.name,
          icon: MousePointerClickIcon,
          iconClassName: "text-muted-foreground",
        })
      ),
    ],
    [canReadWorkflows, canReadAgents, workflows, presets]
  )
}

/**
 * A column heading that sorts the list by it, on the server, so every page
 * follows the order. As in the sessions table.
 */
function SortableHead({
  label,
  column,
  listSort,
  onSort,
  className,
}: {
  label: string
  column: TriggerOrderBy
  listSort: ListSort | null
  onSort: (column: TriggerOrderBy) => void
  className?: string
}) {
  const direction = listSort?.orderBy === column ? listSort.sort : null
  let SortIcon = ArrowUpDownIcon
  let description = `Sort by ${label}`
  if (direction === "asc") {
    SortIcon = ArrowUpIcon
    description = `${label}, sorted ascending. Activate to sort descending.`
  } else if (direction === "desc") {
    SortIcon = ArrowDownIcon
    description = `${label}, sorted descending. Activate to remove sorting.`
  }
  return (
    <button
      type="button"
      onClick={() => onSort(column)}
      aria-pressed={direction !== null}
      aria-label={description}
      className={cn(
        "flex shrink-0 items-center gap-1 text-left transition-colors hover:text-foreground",
        direction ? "text-foreground" : "text-muted-foreground",
        className
      )}
    >
      {label}
      <SortIcon
        className={cn("size-3", direction ? "" : "opacity-50")}
        aria-hidden="true"
      />
    </button>
  )
}

function KindTab({
  value,
  label,
  count,
  icon,
}: {
  value: ListTab
  label: string
  /** Left out when unknown. */
  count?: number
  icon?: React.ReactNode
}) {
  return (
    <TabsTrigger
      value={value}
      disableUnderline
      className="h-full shrink-0 gap-1.5 rounded-none border-b-2 border-transparent px-2.5 text-xs text-muted-foreground hover:text-foreground data-[state=active]:border-foreground data-[state=active]:bg-transparent data-[state=active]:text-foreground"
    >
      {icon}
      {label}
      {count !== undefined ? (
        <span className="text-[10px] font-normal text-muted-foreground">
          {count}
        </span>
      ) : null}
    </TabsTrigger>
  )
}

/**
 * "2 object storage triggers are hidden because your plan doesn't include
 * that kind."
 * The plan keeps such triggers; they come back when it includes the kind.
 */
function LockedTriggersNote({ locked }: { locked: LockedTriggerCount[] }) {
  if (locked.length === 0) {
    return null
  }
  const parts = locked.map(({ kind, count }) => {
    const label = isShownTriggerKind(kind)
      ? TRIGGER_KINDS[kind].label.toLowerCase()
      : (findExtensionTriggerKind(kind)?.label.toLowerCase() ?? kind)
    return `${count} ${label} ${count === 1 ? "trigger" : "triggers"}`
  })
  const total = locked.reduce((sum, { count }) => sum + count, 0)
  return (
    <p className="text-xs text-muted-foreground">
      {parts.join(" and ")} {total === 1 ? "is" : "are"} hidden because your
      plan doesn&apos;t include{" "}
      {locked.length === 1 ? "that kind" : "those kinds"}. Nothing was deleted.
    </p>
  )
}

function TriggerRow({
  workspaceId,
  trigger,
  kindColumn,
}: {
  workspaceId: string
  trigger: TriggerRead
  /** Off inside a kind's tab, where the source column takes its width. */
  kindColumn: boolean
}) {
  const definition = getTriggerKind(trigger)
  const extensionKind = definition
    ? undefined
    : findExtensionTriggerKind(trigger.kind)
  const Icon = definition?.icon ?? extensionKind?.icon ?? ZapIcon
  const source =
    definition?.describeSource(trigger) ??
    extensionKind?.describeSource?.(trigger) ??
    ""
  const href =
    extensionKind?.getHref?.(workspaceId, trigger) ??
    `/workspaces/${workspaceId}/triggers/${trigger.id}`
  return (
    <Link
      href={href}
      className="flex items-center gap-3 py-1 pl-3 pr-4 text-xs transition-colors hover:bg-muted/50"
    >
      <span className="flex size-7 shrink-0 items-center justify-center">
        <Icon className="size-4 text-muted-foreground" />
      </span>
      <span className="w-[220px] shrink-0 truncate">{trigger.name}</span>
      {kindColumn ? (
        <span className="w-[120px] shrink-0 truncate text-muted-foreground">
          {definition?.label ?? extensionKind?.label ?? trigger.kind}
        </span>
      ) : null}
      <span
        className={cn(
          "shrink-0 truncate font-mono text-muted-foreground",
          kindColumn ? "w-[220px]" : "w-[300px]"
        )}
        title={source}
      >
        {source}
      </span>
      <TargetSummary bindings={trigger.bindings} />
      <span className="w-16 shrink-0">
        <TriggerStatusLabel status={trigger.status} />
      </span>
    </Link>
  )
}

function TargetSummary({ bindings }: { bindings: TriggerBindingRead[] }) {
  if (bindings.length === 0) {
    return (
      <span className="min-w-0 flex-1 text-muted-foreground">No targets</span>
    )
  }
  const shown = bindings.slice(0, MAX_TARGETS_SHOWN)
  const hidden = bindings.length - shown.length
  const unhealthy = bindings.filter(
    (binding) => binding.health === "cannot_start"
  )
  const warningTooltip = unhealthy
    .map((binding) =>
      binding.health_reason
        ? `${binding.target_name}: ${binding.health_reason}`
        : `${binding.target_name}: can't start`
    )
    .join("\n")
  return (
    <span className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
      {shown.map((binding) => (
        <TargetChip key={binding.id} binding={binding} />
      ))}
      {hidden > 0 ? (
        <span className="shrink-0 text-muted-foreground">+{hidden}</span>
      ) : null}
      {unhealthy.length > 0 ? (
        <span
          className="inline-flex shrink-0 items-center gap-1 rounded border border-amber-500/40 px-1.5 py-0.5 text-amber-600 dark:text-amber-500"
          title={warningTooltip}
        >
          <TriangleAlertIcon className="size-3 shrink-0" aria-hidden="true" />
          <span>{unhealthy.length} can&apos;t start</span>
        </span>
      ) : null}
    </span>
  )
}

/** A workflow, agent, or extension target: its icon and name, dimmed while offline. */
export function TargetChip({ binding }: { binding: TriggerBindingRead }) {
  let Icon = WorkflowIcon
  if (binding.target_type === "agent") {
    Icon = MousePointerClickIcon
  } else if (binding.target_type !== "workflow") {
    Icon = findExtensionTargetType(binding.target_type)?.icon ?? WorkflowIcon
  }
  const offline = binding.status !== "online"
  const cannotStart = binding.health === "cannot_start"
  const titleParts = [binding.target_name]
  if (offline) {
    titleParts.push("(offline)")
  }
  if (cannotStart) {
    titleParts.push(`— ${binding.health_reason ?? "can't start"}`)
  }
  return (
    <span
      className={cn(
        "inline-flex min-w-0 items-center gap-1 rounded border px-1.5 py-0.5",
        offline && "text-muted-foreground",
        cannotStart && "border-amber-500/40"
      )}
      title={titleParts.join(" ")}
    >
      <Icon className="size-3 shrink-0" />
      <span className="truncate">{binding.target_name}</span>
    </span>
  )
}
