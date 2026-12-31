"use client"

import {
  CalendarIcon,
  CircleDotIcon,
  ClipboardListIcon,
  ExternalLinkIcon,
  MousePointerClickIcon,
  TextIcon,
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
import { FilterResetButton } from "@/components/dashboard/list-controls"
import {
  ExtensionBannersSlot,
  findExtensionTargetType,
  findExtensionTriggerKind,
  getWorkspaceTriggersViews,
} from "@/components/extensions/extension-slots"
import {
  FilterMultiSelect,
  type FilterOption,
} from "@/components/filters/filter-multi-select"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import {
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PageToolbar,
  TablePage,
} from "@/components/page-toolbar"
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
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import { useDebounce } from "@/hooks/use-debounce"
import { useEntitlements } from "@/hooks/use-entitlements"
import {
  type TriggerListFilters,
  type TriggerOrderBy,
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

const SORT_OPTIONS: {
  value: TriggerOrderBy
  label: string
  icon: typeof ZapIcon
}[] = [
  { value: "created_at", label: "Created", icon: CalendarIcon },
  { value: "name", label: "Name", icon: TextIcon },
  { value: "kind", label: "Kind", icon: ZapIcon },
  { value: "status", label: "Status", icon: CircleDotIcon },
]

/** `?order_by=&sort=`; anything else is newest first. */
function parseSort(
  params: URLSearchParams | null
): ListSortValue<TriggerOrderBy> {
  const field = SORT_OPTIONS.find(
    ({ value }) => value === params?.get("order_by")
  )?.value
  return field
    ? { field, direction: params?.get("sort") === "desc" ? "desc" : "asc" }
    : { field: "created_at", direction: "desc" }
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
  listSort: ListSortValue<TriggerOrderBy>
): FormReadMinimal[] {
  if (
    listSort.field === "kind" ||
    (listSort.field === "created_at" && listSort.direction === "desc")
  ) {
    return forms
  }
  const key = (form: FormReadMinimal) => {
    switch (listSort.field) {
      case "name":
        return form.title.toLowerCase()
      case "created_at":
        return form.created_at
      default:
        return form.status
    }
  }
  const sign = listSort.direction === "asc" ? 1 : -1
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
  return value !== null && KIND_TABS.some((kind) => kind === value)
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
 * Lists workspace triggers and workflow-backed forms, with a tab per kind the
 * workspace has (`?kind=`) and Search, Status, and Target filters.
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
  const kindParams = searchParams?.getAll("kind") ?? []
  const kindMode = searchParams?.get("kind_mode")
  // Legacy multi-kind or exclude filter links have no single-tab equivalent.
  const hasUnsupportedKindFilter =
    kindMode === "exclude" || kindParams.length > 1
  const kindParam = hasUnsupportedKindFilter ? null : (kindParams[0] ?? null)
  const activeExtraView =
    kindParam !== null
      ? extraViews.find((view) => view.id === kindParam)
      : undefined
  const requested =
    activeExtraView === undefined && isKindTab(kindParam) ? kindParam : null
  const listSort = parseSort(searchParams)

  const [searchInput, setSearchInput] = useState("")
  const [search] = useDebounce(searchInput.trim(), SEARCH_DEBOUNCE_MS)
  const [statuses, setStatuses] = useState<TriggerStatus[]>([])
  const [targets, setTargets] = useState<TargetValue[]>([])
  // Both statuses selected is the same as none.
  const status = statuses.length === 1 ? statuses[0] : undefined
  const target = targets.at(0)
  const filtered = Boolean(search || status || target)

  const forms = useFormTriggers(workspaceId)
  // The Form tab lists forms only; it reads the list as All does, for counts.
  const queryKind =
    requested !== null && requested !== "form" ? requested : undefined
  const defaultSort =
    listSort.field === "created_at" && listSort.direction === "desc"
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
      orderBy: defaultSort ? undefined : listSort.field,
      sort: defaultSort ? undefined : listSort.direction,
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
  // An unknown, empty, hidden or unsupported kind opens All.
  const redirecting =
    hasUnsupportedKindFilter ||
    (requested !== null && countsKnown && !requestedShown)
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
      params.delete("kind_mode")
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
      params.delete("kind_mode")
      if (next === "all") {
        params.delete("kind")
      } else {
        params.set("kind", next)
      }
    })
  }

  function sortBy(next: ListSortValue<TriggerOrderBy>) {
    replaceParams((params) => {
      if (next.field === "created_at" && next.direction === "desc") {
        params.delete("order_by")
        params.delete("sort")
      } else {
        params.set("order_by", next.field)
        params.set("sort", next.direction)
      }
    })
  }

  function clearFilters() {
    setSearchInput("")
    setStatuses([])
    setTargets([])
  }

  const shownForms =
    tab === "all" || tab === "form"
      ? sortForms(
          filterForms(forms.forms, { search, status, target }),
          listSort
        )
      : []
  const shownTriggers = tab === "form" ? [] : triggers
  // A tab opened from another kind's tab keeps only the counts while its
  // own rows load (see `useTriggers`): show the spinner, not an empty list.
  // Within a tab, a filter change keeps its rows.
  const kindTabLoading =
    tab !== "form" && isPlaceholderData && triggers.length === 0
  const showFormsError = (tab === "all" || tab === "form") && forms.error
  const noRows = shownTriggers.length === 0 && shownForms.length === 0
  const shownCount = shownTriggers.length + shownForms.length
  const hasMoreTriggers = hasNextPage && tab !== "form"
  // Nothing listed with no filter on: the workspace has no triggers yet.
  const workspaceEmpty =
    tab === "all" &&
    !filtered &&
    triggers.length === 0 &&
    !hasNextPage &&
    forms.forms.length === 0 &&
    !forms.isLoading &&
    !error &&
    !forms.error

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
  } else if (workspaceEmpty) {
    body = (
      <ListEmptyState
        icon={ZapIcon}
        title="No triggers yet"
        description={
          canCreate === true
            ? "Create a trigger to start workflows and agents automatically."
            : "Triggers start workflows and agents automatically."
        }
      >
        <LockedTriggersNote locked={locked} />
        <FormsLockedNote locked={forms.locked} />
      </ListEmptyState>
    )
  } else {
    body = (
      <>
        {tab === "all" && (locked.length > 0 || forms.locked) ? (
          <div className="border-b px-3 py-2">
            <LockedTriggersNote locked={locked} />
            <FormsLockedNote locked={forms.locked} />
          </div>
        ) : null}
        <ul aria-label="Triggers">
          {shownTriggers.map((trigger) => (
            <TriggerRow
              key={trigger.id}
              workspaceId={workspaceId}
              trigger={trigger}
            />
          ))}
          <FormTriggerRows workspaceId={workspaceId} forms={shownForms} />
        </ul>
        {error && tab !== "form" ? (
          <p className="px-3 py-2 text-xs text-destructive">
            Couldn't load all triggers. {describeTriggerError(error)}
          </p>
        ) : null}
        {showFormsError ? (
          <p className="px-3 py-2 text-xs text-destructive">
            Couldn't load forms.
          </p>
        ) : null}
        {noRows &&
        !hasMoreTriggers &&
        !(error && tab !== "form") &&
        !showFormsError ? (
          <ListEmptyState
            icon={ZapIcon}
            title="No triggers found"
            description="No triggers found matching your criteria."
          >
            {filtered ? (
              <Button variant="outline" size="sm" onClick={clearFilters}>
                Reset
              </Button>
            ) : null}
          </ListEmptyState>
        ) : null}
      </>
    )
  }

  const allCount =
    (counts ?? []).reduce((sum, { count }) => sum + count, 0) +
    forms.forms.length

  const content = activeExtraView ? (
    <div className="min-h-0 flex-1 overflow-auto">
      <activeExtraView.Component workspaceId={workspaceId} />
    </div>
  ) : (
    <>
      <PageToolbar
        actions={
          <>
            <FilterMultiSelect
              placeholder="Status"
              icon={CircleDotIcon}
              value={statuses}
              options={STATUS_OPTIONS}
              onChange={setStatuses}
              mode="include"
              onModeChange={() => {}}
              allowExclude={false}
            />
            <FilterMultiSelect
              placeholder="Target"
              icon={WorkflowIcon}
              value={targets}
              options={targetOptions}
              // One target at a time: the last pick replaces the first.
              onChange={(values) => {
                const last = values.at(-1)
                setTargets(last ? [last] : [])
              }}
              mode="include"
              onModeChange={() => {}}
              allowExclude={false}
              emptyMessage="No workflows or agents."
            />
            {filtered ? <FilterResetButton onReset={clearFilters} /> : null}
            <ListSortSelect
              value={listSort}
              onChange={sortBy}
              options={SORT_OPTIONS}
            />
            <span className="whitespace-nowrap text-xs text-muted-foreground">
              {shownCount}
              {hasMoreTriggers ? "+" : ""}{" "}
              {shownCount === 1 ? "trigger" : "triggers"}
            </span>
            {hasMoreTriggers ? (
              <Button
                variant="outline"
                size="sm"
                className="h-7"
                disabled={isFetchingNextPage}
                onClick={() => fetchNextPage()}
              >
                {isFetchingNextPage ? "Loading…" : "Load more"}
              </Button>
            ) : null}
          </>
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
      <div className="min-h-0 flex-1">{body}</div>
    </>
  )

  return (
    <TablePage>
      <ExtensionBannersSlot
        placement="workspace-triggers"
        context={{ workspaceId }}
      />
      <Tabs
        value={tab}
        onValueChange={selectTab}
        className="flex min-h-0 flex-1 flex-col"
      >
        {showTabs ? (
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
        ) : null}
        <TabsContent value={tab} className="flex min-h-0 flex-1 flex-col">
          {content}
        </TabsContent>
      </Tabs>
    </TablePage>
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
}: {
  workspaceId: string
  trigger: TriggerRead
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
    <RowMenuTarget>
      <li
        className={cn(
          "flex items-center gap-3 border-b border-border/50 px-3 py-1.5 text-xs transition-colors hover:bg-muted/50",
          PAGE_LIST_ROW_TRAILING_GUTTER_CLASS
        )}
      >
        <Link
          href={href}
          className="flex min-w-0 flex-1 items-center gap-3 focus-visible:underline"
        >
          <span className="flex size-7 shrink-0 items-center justify-center">
            <Icon className="size-4 text-muted-foreground" />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block truncate font-medium">{trigger.name}</span>
            {source ? (
              <span
                className="block truncate text-[11px] text-muted-foreground"
                title={source}
              >
                {source}
              </span>
            ) : null}
          </span>
          <TargetSummary bindings={trigger.bindings} />
          <Badge
            variant="secondary"
            className="h-5 shrink-0 px-2 text-[10px] font-normal"
          >
            {definition?.label ?? extensionKind?.label ?? trigger.kind}
          </Badge>
          <Badge variant="secondary" className="h-5 shrink-0 px-2 font-normal">
            <TriggerStatusLabel status={trigger.status} />
          </Badge>
        </Link>
        <RowMenu>
          <RowMenuButton
            className="shrink-0"
            label={`Open menu for ${trigger.name}`}
          />
          <RowMenuContent align="end">
            <RowMenuItem asChild className="text-xs">
              <Link href={href}>
                <ExternalLinkIcon className="mr-2 size-3" />
                Open trigger
              </Link>
            </RowMenuItem>
          </RowMenuContent>
        </RowMenu>
      </li>
    </RowMenuTarget>
  )
}

function TargetSummary({ bindings }: { bindings: TriggerBindingRead[] }) {
  if (bindings.length === 0) {
    return (
      <span className="shrink-0 text-[11px] text-muted-foreground">
        No targets
      </span>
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
    <span className="flex min-w-0 max-w-[40%] items-center gap-1.5 overflow-hidden text-[11px]">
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
