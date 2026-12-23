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
import {
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import {
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PageFilterBar,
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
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

type ListKind = ShownTriggerKind | "form"

const LIST_KINDS: readonly ListKind[] = [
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

function isListKind(value: string): value is ListKind {
  return LIST_KINDS.some((kind) => kind === value)
}

const KIND_ICON = <ZapIcon className="size-3.5 text-muted-foreground" />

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

/** Lists workspace triggers and workflow-backed forms. */
export function WorkspaceTriggers() {
  const workspaceId = useWorkspaceId()
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const canCreate = useScopeCheck("trigger:create")
  const { hasEntitlement } = useEntitlements()
  const extraViews = getWorkspaceTriggersViews({ workspaceId }).filter(
    (view) => !view.entitlement || hasEntitlement(view.entitlement)
  )
  const activeExtraView = extraViews.find(
    (view) => view.id === searchParams?.get("kind")
  )
  const kindFilter: MultiFilterState<ListKind> = {
    values: (searchParams?.getAll("kind") ?? []).filter(isListKind),
    mode: searchParams?.get("kind_mode") === "exclude" ? "exclude" : "include",
  }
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
    isMultiFilterActive(kindFilter) ||
    isMultiFilterActive(statusFilter) ||
    isMultiFilterActive(targetFilter)
  const filtered = Boolean(search || hasFilterChips)

  const forms = useFormTriggers(workspaceId)
  const singleKind =
    kindFilter.mode === "include" && kindFilter.values.length === 1
      ? kindFilter.values[0]
      : undefined
  const showForms = matchesMultiFilter("form", kindFilter)
  const showTriggers =
    kindFilter.mode === "exclude" ||
    kindFilter.values.some((kind) => kind !== "form") ||
    kindFilter.values.length === 0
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
      kind: singleKind === "form" ? undefined : singleKind,
      status,
      search,
      ...targetFilters(target),
      orderBy: defaultSort ? undefined : listSort.field,
      sort: defaultSort ? undefined : listSort.direction,
    },
  })
  const targetOptions = useTargetOptions(workspaceId)

  const countsByKind = new Map(counts?.map(({ kind, count }) => [kind, count]))
  const kindOptions: FilterOption<ListKind>[] = LIST_KINDS.flatMap((kind) => {
    const count =
      kind === "form"
        ? forms.error
          ? undefined
          : forms.forms.length
        : countsByKind.get(kind)
    if (!count && !kindFilter.values.includes(kind)) {
      return []
    }
    const { label, icon } =
      kind === "form"
        ? { label: "Form", icon: ClipboardListIcon }
        : TRIGGER_KINDS[kind]
    return [
      { value: kind, label, icon, iconClassName: "text-muted-foreground" },
    ]
  })
  // Old deep links to a kind that no longer exists still fall back to the list.
  const redirecting =
    singleKind !== undefined &&
    counts !== undefined &&
    !forms.isLoading &&
    (singleKind === "form"
      ? !forms.error && forms.forms.length === 0
      : !countsByKind.get(singleKind))

  useEffect(() => {
    if (redirecting) {
      const params = new URLSearchParams(searchParams?.toString())
      params.delete("kind")
      const query = params.toString()
      router.replace(query ? `${pathname}?${query}` : (pathname ?? ""))
    }
  }, [redirecting, router, pathname, searchParams])

  function replaceParams(update: (params: URLSearchParams) => void) {
    const params = new URLSearchParams(searchParams?.toString())
    update(params)
    const query = params.toString()
    router.replace(query ? `${pathname}?${query}` : (pathname ?? ""), {
      scroll: false,
    })
  }

  function updateKindFilter(values: string[], mode = kindFilter.mode) {
    replaceParams((params) => {
      params.delete("kind")
      params.delete("kind_mode")
      for (const kind of values.filter(isListKind)) {
        params.append("kind", kind)
      }
      if (values.length > 0 && mode === "exclude") {
        params.set("kind_mode", mode)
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
    setStatusFilter(createEmptyMultiFilter())
    setTargetFilter(createEmptyMultiFilter())
    if (isMultiFilterActive(kindFilter)) {
      updateKindFilter([])
    }
  }

  const shownForms = showForms
    ? sortForms(
        forms.forms.filter((form) => {
          const formStatus = form.status === "online" ? "online" : "offline"
          const formTargets: TargetValue[] = form.workflow_id
            ? [`workflow:${workflowUuidToShortId(form.workflow_id)}`]
            : []
          return (
            form.title.toLowerCase().includes(search.toLowerCase()) &&
            matchesMultiFilter(formStatus, statusFilter) &&
            matchesMultiFilter(formTargets, targetFilter)
          )
        }),
        listSort
      )
    : []
  const shownTriggers = showTriggers
    ? triggers.filter((trigger) => {
        const triggerTargets = trigger.bindings.flatMap(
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
          matchesMultiFilter(trigger.kind, kindFilter) &&
          matchesMultiFilter(trigger.status, statusFilter) &&
          matchesMultiFilter(triggerTargets, targetFilter)
        )
      })
    : []
  const kindLoading = showTriggers && isPlaceholderData && triggers.length === 0
  const showFormsError = showForms && forms.error
  const noRows = shownTriggers.length === 0 && shownForms.length === 0
  const shownCount = shownTriggers.length + shownForms.length
  const hasMoreTriggers = hasNextPage && showTriggers
  const workspaceEmpty =
    !filtered && noRows && !hasNextPage && !error && !forms.error

  let body: React.ReactNode
  if (
    redirecting ||
    (showTriggers && isLoading) ||
    kindLoading ||
    (showForms && shownTriggers.length === 0 && forms.isLoading)
  ) {
    body = <CenteredSpinner />
  } else if (error && noRows && showTriggers) {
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
        {!isMultiFilterActive(kindFilter) &&
        (locked.length > 0 || forms.locked) ? (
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
        {error && showTriggers ? (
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
        !(error && showTriggers) &&
        !showFormsError ? (
          <ListEmptyState
            icon={ZapIcon}
            title="No triggers found"
            description="No triggers found matching your criteria."
          >
            <Button variant="outline" size="sm" onClick={clearFilters}>
              Reset
            </Button>
          </ListEmptyState>
        ) : null}
      </>
    )
  }

  const viewSelect =
    extraViews.length > 0 ? (
      <Select
        value={activeExtraView?.id ?? "all"}
        onValueChange={(next) =>
          replaceParams((params) => {
            params.delete("kind")
            params.delete("kind_mode")
            if (next !== "all") {
              params.set("kind", next)
            }
          })
        }
      >
        <SelectTrigger
          className="h-7 w-auto gap-2 text-xs"
          aria-label="Trigger view"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="all">Triggers</SelectItem>
          {extraViews.map((view) => (
            <SelectItem key={view.id} value={view.id}>
              {view.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    ) : null

  return (
    <TablePage>
      <ExtensionBannersSlot
        placement="workspace-triggers"
        context={{ workspaceId }}
      />
      {activeExtraView ? (
        <>
          <PageToolbar actions={viewSelect} />
          <div className="min-h-0 flex-1">
            <activeExtraView.Component workspaceId={workspaceId} />
          </div>
        </>
      ) : (
        <>
          <PageToolbar
            actions={
              <>
                {viewSelect}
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
              {isMultiFilterActive(kindFilter) ? (
                <CaseMultiFilterChip
                  label="Kind"
                  noun="kind"
                  icon={KIND_ICON}
                  options={kindOptions}
                  value={kindFilter.values}
                  onChange={updateKindFilter}
                  mode={kindFilter.mode}
                  onModeChange={(mode) =>
                    updateKindFilter(kindFilter.values, mode)
                  }
                />
              ) : null}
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
                      key: "kind",
                      label: "Kind",
                      icon: KIND_ICON,
                      options: kindOptions,
                      value: kindFilter.values,
                      onChange: updateKindFilter,
                    },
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
          <div className="min-h-0 flex-1">{body}</div>
        </>
      )}
    </TablePage>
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
