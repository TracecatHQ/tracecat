"use client"

import { useState } from "react"
import type { TriageQueryRead } from "@/client"
import { ObservationItem } from "@/components/cases/triage-observation-item"
import { TriageStatusIcon } from "@/components/cases/triage-status-icon"
import type { ObservationRead } from "@/lib/triage"
import {
  emptyColumnIndexes,
  formatSqlForDisplay,
  resultRows,
  resultSummary,
} from "@/lib/triage-queries"
import { cn } from "@/lib/utils"

/** Props for {@link TriageQueryCell}. */
export interface TriageQueryCellProps {
  query: TriageQueryRead
  /** Observations of the hypothesis; the ones citing this query are shown under it. */
  observations: readonly ObservationRead[]
  /** Every observation on the case, to explain why one did not count. */
  caseObservations: readonly ObservationRead[]
}

/**
 * One step of a hypothesis: the query the agent ran, read-only, with its
 * stored result. Cited rows are highlighted and the observations that cite
 * them are listed under the table.
 */
export function TriageQueryCell({
  query,
  observations,
  caseObservations,
}: TriageQueryCellProps) {
  const [showEmpty, setShowEmpty] = useState(false)
  const allRows = resultRows(query)
  const emptyIndexes = emptyColumnIndexes(query.columns, allRows)
  // A result with only empty columns keeps them: an all-blank table still
  // shows what the query returned.
  const canHide =
    emptyIndexes.length > 0 && emptyIndexes.length < query.columns.length
  const hidden = new Set(canHide && !showEmpty ? emptyIndexes : [])
  const columns = query.columns.filter((_, index) => !hidden.has(index))
  const rows = allRows.map((row) =>
    row.filter((_, index) => !hidden.has(index))
  )
  const linked = observations.filter(
    (observation) => observation.query_id === query.id
  )
  const cited = new Set(query.cited_row_indexes ?? [])
  const lines = formatSqlForDisplay(query.sql).split("\n")
  const title = query.title || "Query"

  return (
    <section aria-label={title} id={`triage-query-${query.id}`}>
      <h4 className="mb-2 text-xs text-muted-foreground">{title}</h4>
      <div className="overflow-hidden rounded-lg border">
        <pre
          aria-label="Query"
          className="bg-muted/40 px-3 py-2.5 font-mono text-[11px] leading-[1.6]"
        >
          {lines.map((line, index) => (
            <div key={index} className="flex gap-4">
              <span
                aria-hidden
                className="w-4 shrink-0 select-none text-right text-muted-foreground/70"
              >
                {index + 1}
              </span>
              <code className="min-w-0 whitespace-pre-wrap break-all">
                {line}
              </code>
            </div>
          ))}
        </pre>
        <div className="flex h-8 items-center gap-2 border-t px-3 text-xs">
          {query.error ? (
            <span
              role="alert"
              className="flex min-w-0 items-center gap-1.5 text-muted-foreground"
              title={query.error}
            >
              <TriageStatusIcon status="failed" />
              <span className="truncate">Query failed: {query.error}</span>
            </span>
          ) : (
            <>
              <span className="font-medium">{resultSummary(query)}</span>
              {cited.size > 0 ? (
                <span className="text-muted-foreground">
                  {cited.size} cited
                </span>
              ) : null}
              {canHide ? (
                <button
                  type="button"
                  aria-pressed={showEmpty}
                  onClick={() => setShowEmpty((value) => !value)}
                  className="ml-auto text-muted-foreground hover:text-foreground"
                >
                  {showEmpty
                    ? "Hide empty columns"
                    : `${emptyIndexes.length} empty ${emptyIndexes.length === 1 ? "column" : "columns"} hidden`}
                </button>
              ) : null}
            </>
          )}
        </div>
        {!query.error && columns.length > 0 && rows.length > 0 ? (
          <div className="overflow-x-auto border-t">
            <table className="w-full border-collapse font-mono text-[11px]">
              <thead>
                <tr>
                  {columns.map((column, index) => (
                    <th
                      key={index}
                      scope="col"
                      className={cn(
                        "max-w-[320px] truncate border-b px-3 py-1.5 text-left font-normal text-muted-foreground",
                        index > 0 && "border-l"
                      )}
                    >
                      {column}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, rowIndex) => (
                  <tr
                    key={rowIndex}
                    data-cited={cited.has(rowIndex)}
                    className={cn(
                      "border-b last:border-b-0",
                      cited.has(rowIndex) && "bg-primary/10"
                    )}
                  >
                    {row.map((cell, cellIndex) => (
                      <td
                        key={cellIndex}
                        title={cell}
                        className={cn(
                          "max-w-[320px] truncate whitespace-nowrap px-3 py-1.5",
                          cellIndex > 0 && "border-l"
                        )}
                      >
                        {cell}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>
      {linked.length > 0 ? (
        <ul className="mt-2 flex flex-col gap-1.5">
          {linked.map((observation) => (
            <ObservationItem
              key={observation.id}
              observation={observation}
              siblings={caseObservations}
              rowLabel={
                typeof observation.query_row_index === "number"
                  ? `Row ${observation.query_row_index + 1}`
                  : undefined
              }
            />
          ))}
        </ul>
      ) : null}
    </section>
  )
}
