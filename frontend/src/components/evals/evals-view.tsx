"use client"

import {
  CalendarIcon,
  CircleCheckIcon,
  FlagIcon,
  GaugeIcon,
  LoaderIcon,
  ScaleIcon,
  SignalIcon,
  ZapIcon,
} from "lucide-react"
import Link from "next/link"
import { type ReactNode, useMemo, useState } from "react"
import type {
  CaseVerdict,
  TriageEvalOutcome,
  TriageEvalRowRead,
} from "@/client"
import { SEVERITIES, VERDICTS } from "@/components/cases/case-categories"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import {
  TriageStatusIcon,
  TriageVerdictIcon,
} from "@/components/cases/triage-status-icon"
import {
  ListCount,
  ListLimitSelect,
  ListPagination,
} from "@/components/dashboard/list-controls"
import {
  EvalFunnel,
  EvalWidgets,
  evalRange,
} from "@/components/evals/evals-charts"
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import UserAvatar from "@/components/user-avatar"
import { ClearFiltersButton } from "@/components/views/saved-view-switcher"
import {
  type TriageEvalFilters,
  useCaseTriageEvalMetrics,
  useCaseTriageEvals,
  useCaseTriageFunnel,
} from "@/hooks/use-case-triage"
import { useDebounce } from "@/hooks/use-debounce"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import {
  EMPTY_VALUE,
  formatBps,
  formatDuration,
  isKeyOf,
  TRIAGE_STATUS_LABELS,
} from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const DEFAULT_LIMIT = 50

const COLUMNS = [
  "Case",
  "Agent verdict",
  "Time to verdict",
  "Final verdict",
  "Overridden",
  "Evidence",
] as const

const RANGE_DAYS = [7, 30, 90] as const
const DEFAULT_RANGE_DAYS = 30

const FILTER_ICON_CLASS = "size-3.5 text-muted-foreground"

/** What each outcome filter value is called. */
export const EVAL_OUTCOME_LABELS: Record<TriageEvalOutcome, string> = {
  correct: "Correct",
  incorrect: "Incorrect",
  overridden: "Overridden",
  not_reviewed: "Not reviewed",
}

const AUTO_CLOSED_LABELS = { true: "Yes", false: "No" } as const

function labelOptions(labels: Record<string, string>): FilterOption<string>[] {
  return Object.entries(labels).map(([value, label]) => ({ value, label }))
}

function badgeOptions(
  badges: Record<string, { label: string; value: string }>
): FilterOption<string>[] {
  return Object.values(badges).map(({ value, label }) => ({ value, label }))
}

const VERDICT_OPTIONS = badgeOptions(VERDICTS)
const SEVERITY_OPTIONS = badgeOptions(SEVERITIES)
const OUTCOME_OPTIONS = labelOptions(EVAL_OUTCOME_LABELS)
const STATUS_OPTIONS = labelOptions(TRIAGE_STATUS_LABELS)
const AUTO_CLOSED_OPTIONS = labelOptions(AUTO_CLOSED_LABELS)

const NO_FILTERS: TriageEvalFilters = {
  search: "",
  engineVerdict: [],
  finalVerdict: [],
  outcome: [],
  severity: [],
  triageStatus: [],
  autoClosed: null,
}

function keysOf<T extends object>(record: T, values: string[]): (keyof T)[] {
  return values.filter((value): value is string & keyof T =>
    isKeyOf(record, value)
  )
}

function noMode() {}

function formatDateTime(value: string | null | undefined): string {
  if (!value) {
    return EMPTY_VALUE
  }
  const date = new Date(value)
  return Number.isNaN(date.getTime())
    ? EMPTY_VALUE
    : date.toLocaleString(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      })
}

function VerdictLabel({
  verdict,
}: {
  verdict: CaseVerdict | null | undefined
}) {
  if (!verdict) {
    return <span className="text-muted-foreground">{EMPTY_VALUE}</span>
  }
  const config = VERDICTS[verdict]
  return (
    <span className="flex items-center gap-1.5">
      <TriageVerdictIcon verdict={verdict} />
      {config.label}
    </span>
  )
}

/**
 * The evals page: how the triage agent's verdicts compare with the analysts'
 * final verdicts, and the triaged cases behind the numbers.
 */
export function EvalsView() {
  const workspaceId = useWorkspaceId()
  const [limit, setLimit] = useState(DEFAULT_LIMIT)
  const [cursors, setCursors] = useState<Array<string | null>>([null])
  const cursor = cursors[cursors.length - 1] ?? null
  const [days, setDays] = useState<number>(DEFAULT_RANGE_DAYS)
  const range = useMemo(() => evalRange(days), [days])
  const { metrics, metricsError } = useCaseTriageEvalMetrics({
    workspaceId,
    range,
  })
  const { funnel, funnelError } = useCaseTriageFunnel({ workspaceId, range })
  const [filters, setFilters] = useState<TriageEvalFilters>(NO_FILTERS)
  const [debouncedSearch] = useDebounce(filters.search, 300)
  const { evalsPage, evalsIsLoading, evalsIsFetching, evalsError } =
    useCaseTriageEvals({
      workspaceId,
      range,
      filters: { ...filters, search: debouncedSearch },
      limit,
      cursor,
    })
  function changeFilters(next: Partial<TriageEvalFilters>) {
    setFilters((current) => ({ ...current, ...next }))
    setCursors([null])
  }
  const autoClosedValue =
    filters.autoClosed === null ? [] : [`${filters.autoClosed}`]
  const chips = [
    {
      key: "engine-verdict",
      label: "Agent verdict",
      noun: "verdicts",
      icon: <ScaleIcon className={FILTER_ICON_CLASS} />,
      options: VERDICT_OPTIONS,
      value: filters.engineVerdict,
      onChange: (next: string[]) =>
        changeFilters({ engineVerdict: keysOf(VERDICTS, next) }),
    },
    {
      key: "final-verdict",
      label: "Final verdict",
      noun: "verdicts",
      icon: <FlagIcon className={FILTER_ICON_CLASS} />,
      options: VERDICT_OPTIONS,
      value: filters.finalVerdict,
      onChange: (next: string[]) =>
        changeFilters({ finalVerdict: keysOf(VERDICTS, next) }),
    },
    {
      key: "outcome",
      label: "Outcome",
      noun: "outcomes",
      icon: <CircleCheckIcon className={FILTER_ICON_CLASS} />,
      options: OUTCOME_OPTIONS,
      value: filters.outcome,
      onChange: (next: string[]) =>
        changeFilters({ outcome: keysOf(EVAL_OUTCOME_LABELS, next) }),
    },
    {
      key: "severity",
      label: "Severity",
      noun: "severities",
      icon: <SignalIcon className={FILTER_ICON_CLASS} />,
      options: SEVERITY_OPTIONS,
      value: filters.severity,
      onChange: (next: string[]) =>
        changeFilters({ severity: keysOf(SEVERITIES, next) }),
    },
    {
      key: "auto-closed",
      label: "Auto-closed",
      noun: "options",
      icon: <ZapIcon className={FILTER_ICON_CLASS} />,
      options: AUTO_CLOSED_OPTIONS,
      value: autoClosedValue,
      onChange: (next: string[]) => {
        // One choice at a time: picking the other value replaces the first.
        const choice = next.find((value) => value !== autoClosedValue[0])
        changeFilters({ autoClosed: choice ? choice === "true" : null })
      },
    },
    {
      key: "triage-status",
      label: "Triage status",
      noun: "statuses",
      icon: <LoaderIcon className={FILTER_ICON_CLASS} />,
      options: STATUS_OPTIONS,
      value: filters.triageStatus,
      onChange: (next: string[]) =>
        changeFilters({ triageStatus: keysOf(TRIAGE_STATUS_LABELS, next) }),
    },
  ]
  const filterProperties: CaseFilterProperty[] = chips.map(
    ({ noun: _noun, ...chip }) => ({ kind: "multi", ...chip })
  )
  const hasChips = chips.some((chip) => chip.value.length > 0)
  const hasFilters = filters.search.trim() !== "" || hasChips
  const { members } = useWorkspaceMembers(workspaceId)
  const analysts = new Map(
    (members ?? []).map((member) => [
      member.user_id,
      {
        name:
          [member.first_name, member.last_name].filter(Boolean).join(" ") ||
          member.email,
        email: member.email,
        firstName: member.first_name,
      },
    ])
  )
  const rows = evalsPage?.items ?? []
  const matchingCount = evalsPage?.total ?? rows.length

  let content: ReactNode
  if (evalsIsLoading) {
    content = <CenteredSpinner />
  } else if (evalsError) {
    content = <AlertNotification level="error" message={evalsError.message} />
  } else if (rows.length === 0) {
    content = (
      <ListEmptyState
        icon={GaugeIcon}
        title={hasFilters ? "No matching cases" : "No triaged cases yet"}
        description={
          hasFilters
            ? "No triaged case in this range matches the search and filters."
            : "Cases created in this range appear here once the triage agent scores them."
        }
      />
    )
  } else {
    content = (
      <div>
        <Table>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              {COLUMNS.map((label) => (
                <TableHead
                  key={label}
                  className={cn(
                    "h-9 whitespace-nowrap text-xs font-medium",
                    PAGE_TABLE_CELL_GUTTER_CLASS
                  )}
                >
                  {label}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((row) => (
              <EvalRow
                key={row.case_id}
                row={row}
                workspaceId={workspaceId}
                overriddenBy={
                  row.overridden_by
                    ? (analysts.get(row.overridden_by) ?? null)
                    : null
                }
              />
            ))}
          </TableBody>
        </Table>
      </div>
    )
  }

  const chartsError = metricsError ?? funnelError

  return (
    <TablePage>
      {metrics ? (
        <EvalWidgets metrics={metrics} range={range} days={days} />
      ) : null}
      {funnel ? <EvalFunnel funnel={funnel} /> : null}
      {chartsError ? (
        <p
          role="alert"
          className="border-b py-2 pl-[18px] pr-4 text-xs text-destructive"
        >
          Could not load eval metrics: {chartsError.message}
        </p>
      ) : null}
      <PageToolbar
        actions={
          <>
            <ListCount
              count={matchingCount}
              label={matchingCount === 1 ? "case" : "cases"}
            />
            <ListPagination
              hasPreviousPage={cursors.length > 1}
              hasNextPage={Boolean(evalsPage?.next_cursor)}
              onPreviousPage={() =>
                setCursors((current) => current.slice(0, -1))
              }
              onNextPage={() => {
                const next = evalsPage?.next_cursor
                if (next) {
                  setCursors((current) => [...current, next])
                }
              }}
              isLoading={evalsIsFetching}
            />
          </>
        }
      >
        <ListHeaderSearch
          aria-label="Search triaged cases"
          placeholder="Search by case title or ID..."
          value={filters.search}
          onChange={(event) => changeFilters({ search: event.target.value })}
        />
      </PageToolbar>
      <PageFilterBar
        trailing={
          <>
            {hasFilters && (
              <ClearFiltersButton
                onClick={() => {
                  setFilters(NO_FILTERS)
                  setCursors([null])
                }}
              />
            )}
            <ListLimitSelect
              value={limit}
              onChange={(next) => {
                setLimit(next)
                setCursors([null])
              }}
            />
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Eval filters</legend>
          <Select
            value={`${days}`}
            onValueChange={(next) => {
              setDays(Number(next))
              setCursors([null])
            }}
          >
            <SelectTrigger
              aria-label="Date range"
              className="h-6 w-auto gap-1.5 rounded-md px-2 text-xs font-medium"
            >
              <CalendarIcon className={FILTER_ICON_CLASS} />
              <span className="text-muted-foreground">Created in the</span>
              <SelectValue />
            </SelectTrigger>
            <SelectContent align="start">
              {RANGE_DAYS.map((option) => (
                <SelectItem key={option} value={`${option}`}>
                  last {option} days
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {chips.map((chip) =>
            chip.value.length > 0 ? (
              <CaseMultiFilterChip
                key={chip.key}
                label={chip.label}
                icon={chip.icon}
                noun={chip.noun}
                options={chip.options}
                value={chip.value}
                onChange={chip.onChange}
                mode="include"
                onModeChange={noMode}
                allowExclude={false}
              />
            ) : null
          )}
          <CaseAddFilterMenu
            properties={filterProperties}
            showLabel={!hasChips}
          />
        </fieldset>
      </PageFilterBar>
      <div className="flex min-h-[240px] flex-1 flex-col">{content}</div>
    </TablePage>
  )
}

function EvalRow({
  row,
  workspaceId,
  overriddenBy,
}: {
  row: TriageEvalRowRead
  workspaceId: string
  /** Name of the analyst who changed the verdict, when it is known. */
  overriddenBy: {
    name: string
    email: string
    firstName?: string | null
  } | null
}) {
  const cellClass = cn(
    "whitespace-nowrap py-2 text-xs",
    PAGE_TABLE_CELL_GUTTER_CLASS
  )
  // A failed run has no verdict, confidence or timing to show.
  const failed = row.triage_status === "failed"
  const severity = SEVERITIES[row.severity]
  const SeverityIcon = severity.icon
  return (
    <TableRow data-overridden={row.overridden}>
      {/* Takes the width the other columns leave and truncates within it. */}
      <TableCell className={cn(cellClass, "w-full min-w-[160px] max-w-0")}>
        <Link
          href={`/workspaces/${workspaceId}/cases/${row.case_id}?tab=hypotheses`}
          className="flex items-center gap-2 hover:underline"
        >
          <span title={`${severity.label} severity`} className="shrink-0">
            <SeverityIcon
              aria-label={`${severity.label} severity`}
              className="size-3.5 text-muted-foreground"
            />
          </span>
          <span className="shrink-0 font-mono text-muted-foreground">
            {row.case_short_id}
          </span>
          <span className="truncate font-medium" title={row.case_summary}>
            {row.case_summary}
          </span>
        </Link>
      </TableCell>
      <TableCell className={cellClass}>
        {failed ? (
          <span className="flex items-center gap-1.5">
            <TriageStatusIcon status="failed" />
            <span title={row.triage_error ?? undefined}>Triage failed</span>
          </span>
        ) : (
          <span className="flex items-center gap-2">
            <VerdictLabel verdict={row.engine_verdict} />
            {row.confidence_bps !== null ? (
              <span
                className="tabular-nums text-muted-foreground"
                title="Confidence in the agent's verdict"
              >
                {formatBps(row.confidence_bps)}
              </span>
            ) : null}
          </span>
        )}
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        {failed || row.time_to_verdict_seconds === null ? (
          <span className="text-muted-foreground">{EMPTY_VALUE}</span>
        ) : (
          formatDuration(row.time_to_verdict_seconds)
        )}
      </TableCell>
      <TableCell className={cellClass}>
        <span className="flex items-center gap-2">
          <VerdictLabel verdict={row.final_verdict} />
          {row.auto_closed ? (
            <span className="text-muted-foreground">Auto-closed</span>
          ) : null}
        </span>
      </TableCell>
      <TableCell className={cellClass}>
        {row.overridden ? (
          <span
            className="flex max-w-[240px] items-center gap-2"
            title={
              overriddenBy
                ? `Overridden by ${overriddenBy.name} (${overriddenBy.email})`
                : undefined
            }
          >
            {overriddenBy ? (
              <UserAvatar
                email={overriddenBy.email}
                firstName={overriddenBy.firstName}
                className="size-5 shrink-0"
                fallbackClassName="text-[9px]"
              />
            ) : null}
            <span className="flex min-w-0 flex-col">
              <span className="truncate font-medium text-primary">
                {overriddenBy ? overriddenBy.name : "Yes"}
              </span>
              {row.overridden_at ? (
                <span className="truncate text-muted-foreground">
                  {formatDateTime(row.overridden_at)}
                </span>
              ) : null}
            </span>
          </span>
        ) : (
          <span className="text-muted-foreground">No</span>
        )}
      </TableCell>
      <TableCell
        className={cn(cellClass, "tabular-nums")}
        title={`${row.hypothesis_count} hypotheses, ${row.observation_count} observations`}
      >
        {row.hypothesis_count}
        <span className="text-muted-foreground">
          {" "}
          / {row.observation_count}
        </span>
      </TableCell>
    </TableRow>
  )
}
