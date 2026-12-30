"use client"

import { GaugeIcon } from "lucide-react"
import Link from "next/link"
import { type ReactNode, useMemo, useState } from "react"
import type { CaseVerdict, TriageEvalRowRead } from "@/client"
import { SEVERITIES, VERDICTS } from "@/components/cases/case-categories"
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
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  PAGE_TABLE_CELL_GUTTER_CLASS,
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
import {
  useCaseTriageEvalMetrics,
  useCaseTriageEvals,
  useCaseTriageFunnel,
} from "@/hooks/use-case-triage"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { EMPTY_VALUE, formatBps, formatDuration } from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const DEFAULT_LIMIT = 50

const COLUMNS = [
  "Case",
  "Severity",
  "Agent verdict",
  "Confidence",
  "Time to verdict",
  "Final verdict",
  "Overridden",
  "Auto-closed",
  "Hypotheses",
  "Observations",
  "Completed",
] as const

const RANGE_DAYS = [7, 30, 90] as const
const DEFAULT_RANGE_DAYS = 30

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
  const Icon = config.icon
  return (
    <span className="flex items-center gap-1.5">
      <Icon className="size-3.5 shrink-0 text-muted-foreground" />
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
  const { evalsPage, evalsIsLoading, evalsIsFetching, evalsError } =
    useCaseTriageEvals({ workspaceId, range, limit, cursor })
  const { members } = useWorkspaceMembers(workspaceId)
  const memberNames = new Map(
    (members ?? []).map((member) => [
      member.user_id,
      [member.first_name, member.last_name].filter(Boolean).join(" ") ||
        member.email,
    ])
  )
  const rows = evalsPage?.items ?? []
  // The page of rows is capped by the limit; the metrics count every triaged case.
  const triagedCount = metrics?.triaged ?? rows.length

  let content: ReactNode
  if (evalsIsLoading) {
    content = <CenteredSpinner />
  } else if (evalsError) {
    content = <AlertNotification level="error" message={evalsError.message} />
  } else if (rows.length === 0) {
    content = (
      <ListEmptyState
        icon={GaugeIcon}
        title="No triaged cases yet"
        description="Cases created in this range appear here once the triage agent scores them."
      />
    )
  } else {
    content = (
      <div className="border-t">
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
                    ? (memberNames.get(row.overridden_by) ?? null)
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
      <PageToolbar
        actions={
          <>
            <ListCount
              count={triagedCount}
              label={triagedCount === 1 ? "case" : "cases"}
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
      </PageToolbar>
      <div className="flex min-h-0 flex-1 flex-col overflow-auto">
        {metrics ? (
          <EvalWidgets metrics={metrics} range={range} days={days} />
        ) : null}
        {funnel ? <EvalFunnel funnel={funnel} /> : null}
        {chartsError ? (
          <p role="alert" className="mx-4 mt-2 text-xs text-destructive">
            Could not load eval metrics: {chartsError.message}
          </p>
        ) : null}
        <div className="mt-3 flex min-h-[240px] flex-1 flex-col">{content}</div>
      </div>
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
  overriddenBy: string | null
}) {
  const cellClass = cn(
    "whitespace-nowrap py-2 text-xs",
    PAGE_TABLE_CELL_GUTTER_CLASS
  )
  const severity = SEVERITIES[row.severity]
  const SeverityIcon = severity.icon
  return (
    <TableRow data-overridden={row.overridden}>
      {/* Takes the width the other columns leave and truncates within it. */}
      <TableCell className={cn(cellClass, "w-full min-w-[260px] max-w-0")}>
        <Link
          href={`/workspaces/${workspaceId}/cases/${row.case_id}?tab=hypotheses`}
          className="flex items-center gap-2 hover:underline"
        >
          <span className="shrink-0 font-mono text-muted-foreground">
            {row.case_short_id}
          </span>
          <span className="truncate font-medium" title={row.case_summary}>
            {row.case_summary}
          </span>
        </Link>
      </TableCell>
      <TableCell className={cellClass}>
        <span className="flex items-center gap-1.5">
          <SeverityIcon className="size-3.5 shrink-0 text-muted-foreground" />
          {severity.label}
        </span>
      </TableCell>
      <TableCell className={cellClass}>
        <VerdictLabel verdict={row.engine_verdict} />
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        {formatBps(row.confidence_bps)}
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        {row.time_to_verdict_seconds === null ? (
          <span className="text-muted-foreground">{EMPTY_VALUE}</span>
        ) : (
          formatDuration(row.time_to_verdict_seconds)
        )}
      </TableCell>
      <TableCell className={cellClass}>
        <VerdictLabel verdict={row.final_verdict} />
      </TableCell>
      <TableCell className={cellClass}>
        {row.overridden ? (
          <span className="flex flex-col">
            <span className="font-medium text-orange-700 dark:text-orange-400">
              Yes{overriddenBy ? `, by ${overriddenBy}` : ""}
            </span>
            {row.overridden_at ? (
              <span className="text-muted-foreground">
                {formatDateTime(row.overridden_at)}
              </span>
            ) : null}
          </span>
        ) : (
          <span className="text-muted-foreground">No</span>
        )}
      </TableCell>
      <TableCell className={cellClass}>
        {row.auto_closed ? (
          <span className="font-medium">Yes</span>
        ) : (
          <span className="text-muted-foreground">No</span>
        )}
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        {row.hypothesis_count}
      </TableCell>
      <TableCell className={cn(cellClass, "tabular-nums")}>
        {row.observation_count}
      </TableCell>
      <TableCell
        className={cn(cellClass, "whitespace-nowrap text-muted-foreground")}
      >
        {formatDateTime(row.completed_at)}
      </TableCell>
    </TableRow>
  )
}
