"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { useVirtualizer } from "@tanstack/react-virtual"
import { format } from "date-fns"
import {
  BoxesIcon,
  CaseSensitiveIcon,
  ChevronRight,
  Clock3,
  FolderTreeIcon,
  GitCommitHorizontal,
  HistoryIcon,
  ShapesIcon,
  SquareFunctionIcon,
} from "lucide-react"
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react"
import type {
  RegistryActionReadMinimal,
  RegistryRepositoryReadMinimal,
  RepositoryStatus,
  tracecat__admin__registry__schemas__RegistryVersionRead,
} from "@/client"
import { adminRegistryListRegistryVersions } from "@/client"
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
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
  matchesMultiFilter,
} from "@/components/filters/multi-filter"
import { getIcon } from "@/components/icons"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortDirection,
  type ListSortFieldOption,
  ListSortSelect,
} from "@/components/list-sort-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import {
  LockedFeatureChip,
  LockedFeatureModal,
} from "@/components/locked-feature-modal"
import { AlertNotification } from "@/components/notifications"
import {
  PAGE_LIST_ROW_GUTTER_CLASS,
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PageFilterBar,
  PageToolbar,
} from "@/components/page-toolbar"
import { actionTypeToLabel } from "@/components/registry/icons"
import {
  getCustomRegistryRepository,
  getRegistryOriginLabel,
  isTracecatRegistryOrigin,
  shortCommitSha,
} from "@/components/registry/utils"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import {
  Item,
  ItemActions,
  ItemContent,
  ItemDescription,
  ItemMedia,
  ItemTitle,
} from "@/components/ui/item"
import {
  RowMenu,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { toast } from "@/components/ui/use-toast"
import { useAdminRegistryStatus } from "@/hooks/use-admin"
import { useAuth } from "@/hooks/use-auth"
import { useRegistryActions, useRegistryRepositories } from "@/lib/hooks"
import { useQueries } from "@/lib/query"
import { cn, copyToClipboard } from "@/lib/utils"

type ActionSortField = "name" | "action" | "namespace"
type ActionSortDirection = ListSortDirection
type TracecatVersionState =
  | { status: "ready"; version: string }
  | { status: "loading" }
  | { status: "truncated" }
  | { status: "unavailable" }
  | { status: "error" }

const PLATFORM_VERSION_FETCH_LIMIT = 200
const ACTION_TYPE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "template", label: actionTypeToLabel.template.label },
  { value: "udf", label: actionTypeToLabel.udf.label },
]
const ACTION_SORT_OPTIONS: Array<ListSortFieldOption<ActionSortField>> = [
  { value: "name", label: "Name", icon: CaseSensitiveIcon },
  { value: "action", label: "Action", icon: SquareFunctionIcon },
  { value: "namespace", label: "Namespace", icon: FolderTreeIcon },
]
type InventoryRow =
  | { kind: "group"; group: RegistryActionGroup; isExpanded: boolean }
  | { kind: "action"; action: RegistryActionReadMinimal }

type RegistryActionGroup = {
  origin: string
  label: string
  kind: "tracecat" | "custom" | "other"
  actions: RegistryActionReadMinimal[]
  metadata: RegistryRepositoryReadMinimal | RepositoryStatus | null
  currentVersionState?: TracecatVersionState | null
}

function buildSearchText(action: RegistryActionReadMinimal): string {
  return [
    action.default_title,
    action.name,
    action.description,
    action.namespace,
    action.action,
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase()
}

function getActionDisplayName(action: RegistryActionReadMinimal): string {
  return action.default_title ?? action.name
}

function isLockedAction(action: RegistryActionReadMinimal): boolean {
  return action.availability?.locked ?? false
}

function getActionSortValue(
  action: RegistryActionReadMinimal,
  field: ActionSortField
): string {
  switch (field) {
    case "name":
      return getActionDisplayName(action)
    case "namespace":
      return action.namespace
    case "action":
    default:
      return action.action
  }
}

function compareActions(
  left: RegistryActionReadMinimal,
  right: RegistryActionReadMinimal,
  field: ActionSortField,
  direction: ActionSortDirection
): number {
  const directionMultiplier = direction === "asc" ? 1 : -1
  const primaryComparison =
    getActionSortValue(left, field).localeCompare(
      getActionSortValue(right, field)
    ) * directionMultiplier

  if (primaryComparison !== 0) {
    return primaryComparison
  }

  const actionComparison =
    left.action.localeCompare(right.action) * directionMultiplier
  if (actionComparison !== 0) {
    return actionComparison
  }

  return (
    getActionDisplayName(left).localeCompare(getActionDisplayName(right)) *
    directionMultiplier
  )
}

function getLastSyncedBadge(lastSyncedAt: string | null | undefined) {
  if (!lastSyncedAt) {
    return (
      <Badge
        key="last-synced"
        variant="secondary"
        className="h-5 px-2 text-[10px] font-normal"
      >
        <Clock3 className="mr-1 size-3" />
        Never synced
      </Badge>
    )
  }

  const syncedAt = new Date(lastSyncedAt)
  const relativeLabel = new Intl.RelativeTimeFormat("en", {
    numeric: "auto",
  })

  const minutes = Math.round((syncedAt.getTime() - Date.now()) / 60000)
  const hours = Math.round(minutes / 60)
  const days = Math.round(hours / 24)

  let value = relativeLabel.format(minutes, "minute")
  if (Math.abs(days) >= 1) {
    value = relativeLabel.format(days, "day")
  } else if (Math.abs(hours) >= 1) {
    value = relativeLabel.format(hours, "hour")
  }

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Badge
          key="last-synced"
          variant="secondary"
          className="h-5 cursor-default px-2 text-[10px] font-normal"
        >
          <Clock3 className="mr-1 size-3" />
          {value}
        </Badge>
      </TooltipTrigger>
      <TooltipContent>{format(syncedAt, "PPpp")}</TooltipContent>
    </Tooltip>
  )
}

function RegistryGroupMetadata({ group }: { group: RegistryActionGroup }) {
  const metadataBadges = [
    group.metadata ? getLastSyncedBadge(group.metadata.last_synced_at) : null,
    group.kind === "tracecat" ? (
      <Badge
        key="version"
        variant="secondary"
        className="h-5 px-2 text-[10px] font-normal"
      >
        <HistoryIcon className="mr-1 size-3" />
        {(() => {
          switch (group.currentVersionState?.status) {
            case "ready":
              return `Version ${group.currentVersionState.version}`
            case "loading":
              return "Version Loading..."
            case "truncated":
              return "Version outside recent history"
            case "error":
            case "unavailable":
            default:
              return "Version Unavailable"
          }
        })()}
      </Badge>
    ) : null,
    group.kind === "custom" && group.metadata?.commit_sha ? (
      <Badge
        key="sha"
        variant="secondary"
        className="h-5 px-2 font-mono text-[10px] font-normal"
      >
        <GitCommitHorizontal className="mr-1 size-3" />
        SHA {shortCommitSha(group.metadata.commit_sha)}
      </Badge>
    ) : null,
  ].filter(Boolean)

  if (metadataBadges.length === 0) {
    return null
  }

  return (
    <div className="flex shrink-0 items-center gap-1">{metadataBadges}</div>
  )
}

/** The workspace Actions page: every registry action, grouped by origin. */
export function WorkspaceActionsInventory() {
  const { user, userIsLoading, userError } = useAuth()
  const canAdministerOrg = useScopeCheck("org:update")
  const canReadPlatformRegistryMetadata = user?.isPlatformAdmin() ?? false
  const { registryActions, registryActionsIsLoading, registryActionsError } =
    useRegistryActions({ includeLocked: true })
  const { repos, reposIsLoading, reposError } = useRegistryRepositories()
  const { status: platformStatus, isLoading: platformStatusIsLoading } =
    useAdminRegistryStatus({
      enabled: canReadPlatformRegistryMetadata,
      // Platform metadata is optional enrichment; a platform admin IP
      // allowlist denial must not toast on workspace pages.
      suppressErrorToast: true,
    })
  const [searchQuery, setSearchQuery] = useState("")
  const [namespaceFilter, setNamespaceFilter] = useState<
    MultiFilterState<string>
  >(createEmptyMultiFilter)
  const [typeFilter, setTypeFilter] = useState<MultiFilterState<string>>(
    createEmptyMultiFilter
  )
  const [originFilter, setOriginFilter] = useState<MultiFilterState<string>>(
    createEmptyMultiFilter
  )
  const [sortField, setSortField] = useState<ActionSortField>("action")
  const [sortDirection, setSortDirection] = useState<ActionSortDirection>("asc")
  const [lockedFeatureDialogOpen, setLockedFeatureDialogOpen] = useState(false)
  const [expandedOrigins, setExpandedOrigins] = useState<
    Record<string, boolean>
  >({})

  const platformRepos = platformStatus?.repositories ?? []
  const platformOriginSet = useMemo(
    () => new Set(platformRepos.map((repo) => repo.origin)),
    [platformRepos]
  )
  const customRepo = useMemo(() => getCustomRegistryRepository(repos), [repos])

  const platformVersionsResults = useQueries({
    queries: platformRepos.map((repo) => ({
      queryKey: ["admin", "registry", "versions", repo.id],
      queryFn: async () =>
        await adminRegistryListRegistryVersions({
          repositoryId: repo.id,
          limit: PLATFORM_VERSION_FETCH_LIMIT,
        }),
      enabled: canReadPlatformRegistryMetadata,
      meta: { suppressErrorToast: true },
    })),
  })

  const platformCurrentVersionStateByOrigin = useMemo(() => {
    const versionsByOrigin = new Map<string, TracecatVersionState>()

    for (const [index, repo] of platformRepos.entries()) {
      if (!repo.current_version_id) {
        versionsByOrigin.set(repo.origin, { status: "unavailable" })
        continue
      }

      const result = platformVersionsResults[index]
      if (result?.isLoading) {
        versionsByOrigin.set(repo.origin, { status: "loading" })
        continue
      }
      if (result?.error) {
        versionsByOrigin.set(repo.origin, { status: "error" })
        continue
      }

      const versions = platformVersionsResults[index]?.data as
        | tracecat__admin__registry__schemas__RegistryVersionRead[]
        | undefined
      const currentVersion =
        versions?.find((version) => version.id === repo.current_version_id) ??
        null

      if (currentVersion) {
        versionsByOrigin.set(repo.origin, {
          status: "ready",
          version: currentVersion.version,
        })
        continue
      }

      if ((versions?.length ?? 0) >= PLATFORM_VERSION_FETCH_LIMIT) {
        versionsByOrigin.set(repo.origin, { status: "truncated" })
        continue
      }

      versionsByOrigin.set(repo.origin, { status: "unavailable" })
    }

    return versionsByOrigin
  }, [platformRepos, platformVersionsResults])

  const repoMetadataByOrigin = useMemo(() => {
    const map = new Map<
      string,
      RegistryRepositoryReadMinimal | RepositoryStatus
    >()

    for (const repo of platformRepos) {
      map.set(repo.origin, repo)
    }

    for (const repo of repos ?? []) {
      map.set(repo.origin, repo)
    }

    return map
  }, [platformRepos, repos])

  const namespaceOptions = useMemo(
    () =>
      Array.from(
        new Set((registryActions ?? []).map((action) => action.namespace))
      )
        .sort((left, right) => left.localeCompare(right))
        .map((value) => ({ value, label: value })),
    [registryActions]
  )

  const originOptions = useMemo(() => {
    const uniqueOrigins = Array.from(
      new Set((registryActions ?? []).map((action) => action.origin))
    ).sort((left, right) => left.localeCompare(right))

    return uniqueOrigins.map((origin) => ({
      value: origin,
      label: getRegistryOriginLabel({
        origin,
        platformOrigins: platformOriginSet,
        customOrigin: customRepo?.origin,
      }),
    }))
  }, [customRepo?.origin, platformOriginSet, registryActions])

  const filteredActions = useMemo(() => {
    const normalizedSearch = searchQuery.trim().toLowerCase()

    return (registryActions ?? []).filter((action) => {
      const matchesSearch =
        normalizedSearch.length === 0 ||
        buildSearchText(action).includes(normalizedSearch)
      const matchesNamespace = matchesMultiFilter(
        action.namespace,
        namespaceFilter
      )
      const matchesType = matchesMultiFilter(action.type, typeFilter)
      const matchesOrigin = matchesMultiFilter(action.origin, originFilter)

      return matchesSearch && matchesNamespace && matchesType && matchesOrigin
    })
  }, [namespaceFilter, originFilter, registryActions, searchQuery, typeFilter])

  const groupedActions = useMemo(() => {
    const grouped = new Map<string, RegistryActionReadMinimal[]>()

    for (const action of filteredActions) {
      const existing = grouped.get(action.origin)
      if (existing) {
        existing.push(action)
      } else {
        grouped.set(action.origin, [action])
      }
    }

    const groups: RegistryActionGroup[] = Array.from(grouped.entries()).map(
      ([origin, actions]) => {
        const kind = isTracecatRegistryOrigin(origin, platformOriginSet)
          ? "tracecat"
          : customRepo?.origin === origin
            ? "custom"
            : "other"

        return {
          origin,
          label: getRegistryOriginLabel({
            origin,
            platformOrigins: platformOriginSet,
            customOrigin: customRepo?.origin,
          }),
          kind,
          actions: [...actions].sort((left, right) =>
            compareActions(left, right, sortField, sortDirection)
          ),
          metadata: repoMetadataByOrigin.get(origin) ?? null,
          currentVersionState:
            kind === "tracecat"
              ? (platformCurrentVersionStateByOrigin.get(origin) ??
                (canReadPlatformRegistryMetadata && platformStatusIsLoading
                  ? { status: "loading" }
                  : { status: "unavailable" }))
              : null,
        }
      }
    )

    return groups.sort((left, right) => {
      const getRank = (group: RegistryActionGroup) => {
        switch (group.kind) {
          case "tracecat":
            return 0
          case "custom":
            return 1
          default:
            return 2
        }
      }

      const rankDifference = getRank(left) - getRank(right)
      if (rankDifference !== 0) {
        return rankDifference
      }

      return left.origin.localeCompare(right.origin)
    })
  }, [
    customRepo?.origin,
    filteredActions,
    canReadPlatformRegistryMetadata,
    platformCurrentVersionStateByOrigin,
    platformOriginSet,
    platformStatusIsLoading,
    repoMetadataByOrigin,
    sortDirection,
    sortField,
  ])

  const rows = useMemo(() => {
    const flat: InventoryRow[] = []
    for (const group of groupedActions) {
      const isExpanded = expandedOrigins[group.origin] ?? true
      flat.push({ kind: "group", group, isExpanded })
      if (isExpanded) {
        for (const action of group.actions) {
          flat.push({ kind: "action", action })
        }
      }
    }
    return flat
  }, [groupedActions, expandedOrigins])

  const listRef = useRef<HTMLDivElement>(null)
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => listRef.current,
    estimateSize: (i) => (rows[i]?.kind === "group" ? 33 : 45),
    getItemKey: (i) => {
      const row = rows[i]
      return row.kind === "group" ? `group:${row.group.origin}` : row.action.id
    },
    overscan: 10,
  })

  const toggleOrigin = useCallback((origin: string) => {
    setExpandedOrigins((current) => ({
      ...current,
      [origin]: !(current[origin] ?? true),
    }))
  }, [])
  const openLockedFeatureDialog = useCallback(
    () => setLockedFeatureDialogOpen(true),
    []
  )

  useEffect(() => {
    setExpandedOrigins((current) => {
      const next = { ...current }
      let changed = false

      for (const group of groupedActions) {
        if (next[group.origin] === undefined) {
          next[group.origin] = true
          changed = true
        }
      }

      return changed ? next : current
    })
  }, [groupedActions])

  const hasFilterChips =
    isMultiFilterActive(namespaceFilter) ||
    isMultiFilterActive(typeFilter) ||
    isMultiFilterActive(originFilter)
  const hasFilters = searchQuery.trim().length > 0 || hasFilterChips

  const actionFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "namespace",
      label: "Namespace",
      icon: <FolderTreeIcon className="size-3.5 text-muted-foreground" />,
      options: namespaceOptions,
      value: namespaceFilter.values,
      onChange: (values) => setNamespaceFilter((prev) => ({ ...prev, values })),
    },
    {
      kind: "multi",
      key: "type",
      label: "Type",
      icon: <ShapesIcon className="size-3.5 text-muted-foreground" />,
      options: ACTION_TYPE_OPTIONS,
      value: typeFilter.values,
      onChange: (values) => setTypeFilter((prev) => ({ ...prev, values })),
    },
    {
      kind: "multi",
      key: "origin",
      label: "Origin",
      icon: <BoxesIcon className="size-3.5 text-muted-foreground" />,
      options: originOptions,
      value: originFilter.values,
      onChange: (values) => setOriginFilter((prev) => ({ ...prev, values })),
    },
  ]

  function resetFilters() {
    setSearchQuery("")
    setNamespaceFilter(createEmptyMultiFilter())
    setTypeFilter(createEmptyMultiFilter())
    setOriginFilter(createEmptyMultiFilter())
  }

  if (
    userIsLoading ||
    canAdministerOrg === undefined ||
    registryActionsIsLoading ||
    reposIsLoading
  ) {
    return <CenteredSpinner />
  }

  const primaryError = userError ?? registryActionsError ?? reposError

  if (primaryError) {
    return (
      <AlertNotification
        level="error"
        message={
          primaryError instanceof Error
            ? primaryError.message
            : "Error loading actions."
        }
      />
    )
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <LockedFeatureModal
        open={lockedFeatureDialogOpen}
        onOpenChange={setLockedFeatureDialogOpen}
      />
      <PageToolbar
        actions={<ListCount count={filteredActions.length} label="actions" />}
      >
        <ListHeaderSearch
          placeholder="Search actions..."
          value={searchQuery}
          onChange={(event) => setSearchQuery(event.target.value)}
        />
      </PageToolbar>
      <PageFilterBar
        className="flex-nowrap items-start"
        trailing={
          <>
            <ListSortSelect
              value={{ field: sortField, direction: sortDirection }}
              onChange={(next) => {
                setSortField(next.field)
                setSortDirection(next.direction)
              }}
              options={ACTION_SORT_OPTIONS}
            />
            {hasFilters ? <FilterResetButton onReset={resetFilters} /> : null}
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Action filters</legend>
          {isMultiFilterActive(namespaceFilter) ? (
            <CaseMultiFilterChip
              label="Namespace"
              noun="namespace"
              icon={
                <FolderTreeIcon className="size-3.5 text-muted-foreground" />
              }
              options={namespaceOptions}
              value={namespaceFilter.values}
              onChange={(values) =>
                setNamespaceFilter((prev) => ({ ...prev, values }))
              }
              mode={namespaceFilter.mode}
              onModeChange={(mode) =>
                setNamespaceFilter((prev) => ({ ...prev, mode }))
              }
            />
          ) : null}
          {isMultiFilterActive(typeFilter) ? (
            <CaseMultiFilterChip
              label="Type"
              noun="type"
              icon={<ShapesIcon className="size-3.5 text-muted-foreground" />}
              options={ACTION_TYPE_OPTIONS}
              value={typeFilter.values}
              onChange={(values) =>
                setTypeFilter((prev) => ({ ...prev, values }))
              }
              mode={typeFilter.mode}
              onModeChange={(mode) =>
                setTypeFilter((prev) => ({ ...prev, mode }))
              }
            />
          ) : null}
          {isMultiFilterActive(originFilter) ? (
            <CaseMultiFilterChip
              label="Origin"
              noun="origin"
              icon={<BoxesIcon className="size-3.5 text-muted-foreground" />}
              options={originOptions}
              value={originFilter.values}
              onChange={(values) =>
                setOriginFilter((prev) => ({ ...prev, values }))
              }
              mode={originFilter.mode}
              onModeChange={(mode) =>
                setOriginFilter((prev) => ({ ...prev, mode }))
              }
            />
          ) : null}
          <CaseAddFilterMenu
            properties={actionFilterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>

      <div
        ref={listRef}
        className="no-scrollbar min-h-0 flex-1 overflow-y-auto overflow-x-hidden"
      >
        {groupedActions.length === 0 ? (
          <ListEmptyState
            icon={SquareFunctionIcon}
            title="No actions found"
            description="No actions found matching your criteria."
          />
        ) : (
          <div
            className="relative w-full"
            style={{ height: virtualizer.getTotalSize() + 40 }}
          >
            {virtualizer.getVirtualItems().map((item) => {
              const row = rows[item.index]
              return (
                <div
                  key={item.key}
                  data-index={item.index}
                  ref={virtualizer.measureElement}
                  className="absolute left-0 top-0 w-full border-b border-border/50"
                  style={{ transform: `translateY(${item.start}px)` }}
                >
                  {row.kind === "group" ? (
                    <RegistryGroupHeader
                      group={row.group}
                      isExpanded={row.isExpanded}
                      onToggle={toggleOrigin}
                    />
                  ) : (
                    <RegistryActionRow
                      action={row.action}
                      onLockedClick={openLockedFeatureDialog}
                    />
                  )}
                </div>
              )
            })}
          </div>
        )}
      </div>
    </div>
  )
}

const RegistryGroupHeader = memo(function RegistryGroupHeader({
  group,
  isExpanded,
  onToggle,
}: {
  group: RegistryActionGroup
  isExpanded: boolean
  onToggle: (origin: string) => void
}) {
  const primaryLabel = group.kind === "tracecat" ? group.origin : group.label
  const showSecondaryOrigin = primaryLabel !== group.origin
  return (
    <button
      type="button"
      data-state={isExpanded ? "open" : "closed"}
      aria-expanded={isExpanded}
      onClick={() => onToggle(group.origin)}
      className={cn(
        "flex w-full items-center gap-2 py-1 pl-3.5 text-left transition-colors hover:bg-muted/50 [&[data-state=open]_.chevron]:rotate-90",
        PAGE_LIST_ROW_TRAILING_GUTTER_CLASS
      )}
    >
      <div className="flex h-6 w-6 shrink-0 items-center justify-center">
        <ChevronRight className="chevron size-4 text-muted-foreground transition-transform duration-200" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 items-center gap-2">
          <span className="truncate text-xs font-medium">{primaryLabel}</span>
          <span className="text-xs text-muted-foreground">
            {group.actions.length}
          </span>
        </div>
        {showSecondaryOrigin ? (
          <div className="truncate text-xs text-muted-foreground">
            {group.origin}
          </div>
        ) : null}
      </div>
      <RegistryGroupMetadata group={group} />
    </button>
  )
})

const RegistryActionRow = memo(function RegistryActionRow({
  action,
  onLockedClick,
}: {
  action: RegistryActionReadMinimal
  onLockedClick: () => void
}) {
  const typeLabel = actionTypeToLabel[action.type].label
  const actionTitle = getActionDisplayName(action)
  const isLocked = isLockedAction(action)

  const badges = (
    <>
      <Badge variant="secondary" className="h-5 px-2 text-[10px] font-normal">
        {typeLabel}
      </Badge>
      <Badge variant="secondary" className="h-5 px-2 text-[10px] font-normal">
        {action.namespace}
      </Badge>
    </>
  )

  const rowContent = (
    <>
      <ItemMedia
        className={cn("translate-y-0 self-center", isLocked && "opacity-70")}
      >
        {getIcon(action.action, {
          className: cn("size-6 rounded border", isLocked && "opacity-70"),
        })}
      </ItemMedia>
      <ItemContent className="min-w-0 gap-0">
        <ItemTitle
          className={cn(
            "flex w-full min-w-0 items-center gap-2 text-xs",
            isLocked && "text-muted-foreground"
          )}
        >
          <span className="truncate">{actionTitle}</span>
          {isLocked ? (
            <button
              type="button"
              className="shrink-0 rounded-full border-0 bg-transparent p-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              onClick={onLockedClick}
            >
              <LockedFeatureChip />
            </button>
          ) : null}
        </ItemTitle>
        <ItemDescription className="truncate font-mono text-[11px]">
          {action.action}
        </ItemDescription>
      </ItemContent>
      <ItemActions className="ml-auto flex shrink-0 items-center gap-1.5 pl-3">
        {badges}
        <RowMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" className="size-8 p-0">
              <span className="sr-only">Open menu</span>
              <DotsHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <RowMenuContent align="end">
            <RowMenuItem
              onSelect={async () => {
                try {
                  await copyToClipboard({
                    value: action.action,
                  })
                  toast({
                    title: "Action name copied",
                    description: action.action,
                  })
                } catch (error) {
                  console.error(error)
                  toast({
                    title: "Failed to copy action name",
                    description: "Please try again or copy manually",
                    variant: "destructive",
                  })
                }
              }}
            >
              Copy action name
            </RowMenuItem>
          </RowMenuContent>
        </RowMenu>
      </ItemActions>
    </>
  )

  if (isLocked) {
    return (
      <RowMenuTarget>
        <Item
          variant="default"
          size="sm"
          className={cn(
            "w-full flex-nowrap rounded-none border-none py-1.5 text-left text-muted-foreground",
            PAGE_LIST_ROW_GUTTER_CLASS
          )}
        >
          {rowContent}
        </Item>
      </RowMenuTarget>
    )
  }

  return (
    <RowMenuTarget>
      <Item
        variant="default"
        size="sm"
        className={cn(
          "w-full flex-nowrap rounded-none border-none py-1.5 text-left",
          PAGE_LIST_ROW_GUTTER_CLASS
        )}
      >
        {rowContent}
      </Item>
    </RowMenuTarget>
  )
})
