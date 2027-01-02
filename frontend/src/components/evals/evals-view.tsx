"use client"

import {
  CalendarIcon,
  CircleCheckIcon,
  EyeIcon,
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
import { TriageReviewBadge } from "@/components/cases/triage-review-badge"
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
  ReviewWidgets,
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
  TRIAGE_CLASS_LABELS,
  TRIAGE_STATUS_LABELS,
  TRIAGE_VERDICTS,
} from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const DEFAULT_LIMIT = 50

const COLUMNS = [
  "Case",
  "Agent pick",
  "Saved verdict",
  "Final verdict",
  "Agent time",
  "Analyst time",
  "Hypotheses / calls",
] as const

const RANGE_DAYS = [7, 30, 90] as const
const DEFAULT_RANGE_DAYS = 30

const FILTER_ICON_CLASS = "size-3.5 text-muted-foreground"

/** What each outcome filter value is called. */
export const EVAL_OUTCOME_LABELS: Record<TriageEvalOutcome, string> = {
  correct: "Correct",
  incorrect: "Incorrect",
  overridden: "Changed by analyst",
  not_reviewed: "Not reviewed",
}

const YES_NO_LABELS = { true: "Yes", false: "No" } as const

function labelOptions(labels: Record<string, string>): FilterOption<string>[] {
  return Object.entries(labels).map(([value, label]) => ({ value, label }))
}

function badgeOptions(
  badges: Record<string, { label: string; value: string }>
): FilterOption<string>[] {
  return Object.values(badges).map(({ value, label }) => ({ value, label }))
}

const VERDICT_OPTIONS = badgeOptions(VERDICTS)
/** Triage can only save four of the case verdicts. */
const SAVED_VERDICT_OPTIONS = VERDICT_OPTIONS.filter((option) =>
  TRIAGE_VERDICTS.some((verdict) => verdict === option.value)
)
const SEVERITY_OPTIONS = badgeOptions(SEVERITIES)
const OUTCOME_OPTIONS = labelOptions(EVAL_OUTCOME_LABELS)
const STATUS_OPTIONS = labelOptions(TRIAGE_STATUS_LABELS)
const YES_NO_OPTIONS = labelOptions(YES_NO_LABELS)

const NO_FILTERS: TriageEvalFilters = {
  search: "",
  triageVerdict: [],
  needsReview: null,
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

/** A yes/no filter as the chip's list of selected values. */
function yesNoValue(filter: boolean | null): string[] {
  return filter === null ? [] : [`${filter}`]
}

/** One choice at a time: picking the other value replaces the first. */
function nextYesNo(current: boolean | null, next: string[]): boolean | null {
  const choice = next.find((value) => value !== `${current}`)
  return choice ? choice === "true" : null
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

function Duration({ seconds }: { seconds: number | null | undefined }) {
  if (seconds === null || seconds === undefined) {
    return <span className="text-muted-foreground">{EMPTY_VALUE}</span>
  }
  return formatDuration(seconds)
}

/**
 * The evals page: how the triage agent's picks compare with the analysts'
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
  const chips = [
    {
      key: "needs-review",
      label: "Needs review",
      noun: "options",
      icon: <EyeIcon className={FILTER_ICON_CLASS} />,
      options: YES_NO_OPTIONS,
      value: yesNoValue(filters.needsReview),
      onChange: (next: string[]) =>
        changeFilters({ needsReview: nextYesNo(filters.needsReview, next) }),
    },
    {
      key: "saved-verdict",
      label: "Saved verdict",
      noun: "verdicts",
      icon: <ScaleIcon className={FILTER_ICON_CLASS} />,
      options: SAVED_VERDICT_OPTIONS,
      value: filters.triageVerdict,
      onChange: (next: string[]) =>
        changeFilters({ triageVerdict: keysOf(VERDICTS, next) }),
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
      options: YES_NO_OPTIONS,
      value: yesNoValue(filters.autoClosed),
      onChange: (next: string[]) =>
        changeFilters({ autoClosed: nextYesNo(filters.autoClosed, next) }),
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
        <>
          <EvalWidgets metrics={metrics} range={range} days={days} />
          <ReviewWidgets metrics={metrics} days={days} />
        </>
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
  const changeLabel = [
    "Changed",
    overriddenBy ? `by ${overriddenBy.name} (${overriddenBy.email})` : null,
    row.overridden_at ? `on ${formatDateTime(row.overridden_at)}` : null,
  ]
    .filter(Boolean)
    .join(" ")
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
            {row.triage_class ? (
              TRIAGE_CLASS_LABELS[row.triage_class]
            ) : (
              <span className="text-muted-foreground">{EMPTY_VALUE}</span>
            )}
            {row.confidence_bps !== null ? (
              <span
                className="tabular-nums text-muted-foreground"
                title="The agent's confidence in its pick"
              >
                {formatBps(row.confidence_bps)}
              </span>
            ) : null}
          </span>
        )}
      </TableCell>
      <TableCell className={cellClass}>
        <span className="flex items-center gap-2">
          <VerdictLabel verdict={failed ? null : row.triage_verdict} />
          {failed ? null : (
            <TriageReviewBadge workspaceId={workspaceId} triage={row} />
          )}
        </span>
      </TableCell>
      <TableCell className={cellClass}>
        <span className="flex items-center gap-2">
          <VerdictLabel verdict={row.final_verdict} />
          {row.overridden ? (
            <span title={changeLabel} className="text-muted-foreground">
              {overriddenBy ? (
                <UserAvatar
                  email={overriddenBy.email}
                  firstName={overriddenBy.firstName}
                  className="size-5 shrink-0"
                  fallbackClassName="text-[9px]"
                />
              ) : (
                "Changed"
              )}
              {overriddenBy ? (
                <span className="sr-only">{changeLabel}</span>
              ) : null}
            </span>
          ) : null}
          {row.auto_closed ? (
            <span className="text-muted-foreground">Auto-closed</span>
          ) : null}
        </span>
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        <Duration seconds={failed ? null : row.time_to_verdict_seconds} />
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        <Duration seconds={row.time_to_human_verdict_seconds} />
      </TableCell>
      <TableCell
        className={cn(cellClass, "tabular-nums")}
        title={`${row.hypothesis_count} hypotheses, ${row.tool_call_count} tool calls`}
      >
        {row.hypothesis_count}
        <span className="text-muted-foreground"> / {row.tool_call_count}</span>
      </TableCell>
    </TableRow>
  )
}
