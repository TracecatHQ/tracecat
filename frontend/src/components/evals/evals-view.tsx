"use client"

import { GaugeIcon } from "lucide-react"
import Link from "next/link"
import { type ReactNode, useState } from "react"
import type {
  CaseVerdict,
  TriageEvalMetricsRead,
  TriageEvalRowRead,
} from "@/client"
import { SEVERITIES, VERDICTS } from "@/components/cases/case-categories"
import {
  ListCount,
  ListLimitSelect,
  ListPagination,
} from "@/components/dashboard/list-controls"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  PAGE_TABLE_CELL_GUTTER_CLASS,
  PageToolbar,
  TablePage,
} from "@/components/page-toolbar"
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
} from "@/hooks/use-case-triage"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { EMPTY_VALUE, formatBps } from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const DEFAULT_LIMIT = 50

const COLUMNS = [
  "Case",
  "Severity",
  "Agent verdict",
  "Confidence",
  "Final verdict",
  "Overridden",
  "Auto-closed",
  "Hypotheses",
  "Observations",
  "Completed",
] as const

function metricCards(metrics: TriageEvalMetricsRead | undefined) {
  return [
    {
      label: "Triaged",
      value: metrics ? metrics.triaged.toLocaleString() : EMPTY_VALUE,
    },
    { label: "Accuracy", value: formatBps(metrics?.accuracy_bps) },
    { label: "Precision", value: formatBps(metrics?.precision_bps) },
    { label: "Recall", value: formatBps(metrics?.recall_bps) },
    { label: "Override rate", value: formatBps(metrics?.override_rate_bps) },
    {
      label: "Auto-close rate",
      value: formatBps(metrics?.auto_close_rate_bps),
    },
    {
      label: "Mean confidence",
      value: formatBps(metrics?.mean_confidence_bps),
    },
  ]
}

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
  const { metrics, metricsError } = useCaseTriageEvalMetrics({ workspaceId })
  const { evalsPage, evalsIsLoading, evalsIsFetching, evalsError } =
    useCaseTriageEvals({ workspaceId, limit, cursor })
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
        description="Cases appear here once the triage agent gives them a verdict."
      />
    )
  } else {
    content = (
      <div className="min-h-0 flex-1 overflow-auto">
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

  return (
    <TablePage>
      <section
        aria-label="Eval metrics"
        className="mx-4 mt-3 grid shrink-0 grid-cols-2 gap-y-3 rounded-lg border py-3 sm:grid-cols-4 xl:grid-cols-7"
      >
        {metricCards(metrics).map((card) => (
          <div key={card.label} className="flex flex-col gap-0.5 px-4">
            <span className="text-xs text-muted-foreground">{card.label}</span>
            <span className="text-xl font-medium tabular-nums">
              {card.value}
            </span>
          </div>
        ))}
      </section>
      {metricsError ? (
        <p role="alert" className="mx-4 mt-2 text-xs text-destructive">
          Could not load eval metrics: {metricsError.message}
        </p>
      ) : null}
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
        <span className="text-xs font-medium">Triaged cases</span>
      </PageToolbar>
      <div className="flex min-h-0 flex-1 flex-col">{content}</div>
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
