"use client"

import {
  CircleCheckIcon,
  CircleDotIcon,
  CircleHelpIcon,
  CircleXIcon,
  ConeIcon,
  DatabaseIcon,
  type LucideIcon,
  MousePointerClickIcon,
  PlusIcon,
  UserIcon,
} from "lucide-react"
import { type ReactNode, useState } from "react"
import type { HypothesisRead, HypothesisStatus } from "@/client"
import { AddHypothesisDialog } from "@/components/cases/add-hypothesis-dialog"
import {
  getCategoryTextClass,
  STATUSES,
} from "@/components/cases/case-categories"
import { ObservationItem } from "@/components/cases/triage-observation-item"
import { TriageQueryCell } from "@/components/cases/triage-query-cell"
import { TriageStatusIcon } from "@/components/cases/triage-status-icon"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { useCaseTriage } from "@/hooks/use-case-triage"
import { useHypothesisCards } from "@/hooks/use-hypothesis-cards"
import {
  HYPOTHESIS_KIND_LABELS,
  HYPOTHESIS_STATUS_LABELS,
  hypothesisObservations,
  isTriageActive,
  isTriageRerun,
  MITRE_TACTIC_LABELS,
  type ObservationRead,
  orderHypothesisTree,
} from "@/lib/triage"
import { cn } from "@/lib/utils"

/** Left padding added per level of the hypothesis tree, in pixels. */
const DEPTH_INDENT_PX = 12

/** Selects the queries the agent ran without attaching them to a hypothesis. */
const UNATTACHED_KEY = "unattached"

/** How many known hypotheses the panel loads to name linked cards. */
const CARD_LOOKUP_LIMIT = 200

const STATUS_ICONS: Record<HypothesisStatus, LucideIcon> = {
  open: CircleDotIcon,
  supported: CircleCheckIcon,
  refuted: CircleXIcon,
  inconclusive: CircleHelpIcon,
}

// The case status colors: resolved for supported, on hold for inconclusive.
const STATUS_ICON_CLASS: Record<HypothesisStatus, string> = {
  open: "text-primary",
  supported: getCategoryTextClass(STATUSES.resolved.color),
  refuted: "text-muted-foreground",
  inconclusive: getCategoryTextClass(STATUSES.on_hold.color),
}

const BADGE_CLASS = "h-5 px-1.5 text-[11px] font-normal text-muted-foreground"

/** Props for {@link CaseHypothesesPanel}. */
export interface CaseHypothesesPanelProps {
  caseId: string
  workspaceId: string
}

/**
 * The Hypotheses tab of a case: the hypotheses on the left, and for the
 * selected one each query the agent ran with its result and the observations
 * that cite it. Analysts can add a hypothesis, which re-runs triage. The
 * triage status and verdict are in the case sidebar.
 */
export function CaseHypothesesPanel({
  caseId,
  workspaceId,
}: CaseHypothesesPanelProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  const [selectedKey, setSelectedKey] = useState<string | null>(null)
  const { caseTriage, caseTriageIsLoading, caseTriageError } = useCaseTriage({
    workspaceId,
    caseId,
  })
  const { cardsPage } = useHypothesisCards({
    workspaceId,
    limit: CARD_LOOKUP_LIMIT,
  })

  if (caseTriageIsLoading) {
    return <CenteredSpinner />
  }
  if (caseTriageError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading hypotheses: ${caseTriageError.message}`}
      />
    )
  }

  const hypotheses = orderHypothesisTree(caseTriage?.hypotheses ?? [])
  const unattached = caseTriage?.queries ?? []
  const caseObservations = hypotheses.flatMap(hypothesisObservations)
  const cards = cardsPage?.items ?? []
  const cardTitles = new Map(cards.map((card) => [card.id, card.title]))
  const selected =
    hypotheses.find((hypothesis) => hypothesis.id === selectedKey) ?? null
  const showUnattached =
    unattached.length > 0 &&
    (selectedKey === UNATTACHED_KEY || hypotheses.length === 0)
  const shown = showUnattached ? null : (selected ?? hypotheses[0] ?? null)
  const addButton = (
    <Button
      variant="outline"
      size="sm"
      className="h-7"
      onClick={() => setDialogOpen(true)}
    >
      <PlusIcon className="mr-1 size-3.5" />
      Add hypothesis
    </Button>
  )
  // The case details rail is hidden on this tab, so a run in progress or a
  // failed run is said here.
  let triageNote: ReactNode = null
  if (caseTriage && isTriageActive(caseTriage.status)) {
    triageNote = (
      <p
        role="status"
        className="mb-1 flex items-center gap-2 px-2 py-1 text-xs text-muted-foreground"
      >
        <TriageStatusIcon status="running" />
        {isTriageRerun(caseTriage.status, caseTriage.run_count)
          ? "Triage is re-running"
          : "Triage is running"}
      </p>
    )
  } else if (caseTriage?.status === "failed") {
    triageNote = (
      <p
        role="alert"
        className="mb-1 flex items-start gap-2 px-2 py-1 text-xs text-muted-foreground"
      >
        <TriageStatusIcon status="failed" className="mt-0.5" />
        <span>
          Triage failed{caseTriage.error ? `: ${caseTriage.error}` : ""}
        </span>
      </p>
    )
  }
  let emptyDescription = "This case has not been triaged."
  if (caseTriage?.status === "failed") {
    emptyDescription = caseTriage.error
      ? `Triage failed: ${caseTriage.error}`
      : "Triage failed before the agent recorded a hypothesis."
  } else if (caseTriage) {
    emptyDescription =
      "The triage agent has not recorded a hypothesis for this case."
  }
  const dialog = (
    <AddHypothesisDialog
      open={dialogOpen}
      onOpenChange={setDialogOpen}
      caseId={caseId}
      workspaceId={workspaceId}
      hypotheses={hypotheses}
      cards={cards.filter((card) => card.enabled !== false)}
    />
  )

  if (hypotheses.length === 0 && unattached.length === 0) {
    return (
      <>
        <ListEmptyState
          icon={ConeIcon}
          title="No hypotheses yet"
          description={
            caseTriage?.status === "failed" ? (
              <>
                <TriageStatusIcon
                  status="failed"
                  className="mr-1.5 inline-block align-[-2px]"
                />
                {emptyDescription}
              </>
            ) : (
              emptyDescription
            )
          }
        >
          {addButton}
        </ListEmptyState>
        {dialog}
      </>
    )
  }

  return (
    <div className="grid min-h-0 grid-cols-[clamp(240px,26%,380px)_minmax(0,1fr)] items-start [@container(max-width:640px)]:grid-cols-1 [@container(max-width:640px)]:gap-4">
      <nav
        aria-label="Hypotheses"
        className="group/hypotheses sticky top-0 flex flex-col gap-0.5 pr-4"
      >
        {triageNote}
        {hypotheses.map((hypothesis) => (
          <HypothesisNavItem
            key={hypothesis.id}
            hypothesis={hypothesis}
            selected={shown?.id === hypothesis.id}
            onSelect={() => setSelectedKey(hypothesis.id)}
          />
        ))}
        {unattached.length > 0 ? (
          <NavButton
            selected={showUnattached}
            onSelect={() => setSelectedKey(UNATTACHED_KEY)}
            icon={
              <DatabaseIcon className="size-3.5 shrink-0 text-muted-foreground" />
            }
            title="Other queries"
            steps={unattached.map((query) => ({
              key: query.id,
              title: query.title || "Query",
              href: `#triage-query-${query.id}`,
            }))}
          />
        ) : null}
        <button
          type="button"
          onClick={() => setDialogOpen(true)}
          className="flex w-full items-center gap-2 rounded-md py-1.5 pl-2 pr-2 text-left text-xs text-muted-foreground opacity-0 hover:bg-muted/60 hover:text-foreground focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring group-hover/hypotheses:opacity-100 [@media(hover:none)]:opacity-100"
        >
          <PlusIcon className="size-3.5 shrink-0" />
          Add hypothesis
        </button>
      </nav>
      <div className="flex min-w-0 flex-col gap-6 pl-2 [@container(max-width:640px)]:pl-0">
        {shown ? (
          <HypothesisDetail
            hypothesis={shown}
            caseObservations={caseObservations}
            cardTitle={
              shown.card_id ? cardTitles.get(shown.card_id) : undefined
            }
          />
        ) : (
          <>
            <header className="flex flex-col gap-1">
              <h3 className="text-sm font-medium">Other queries</h3>
              <p className="text-xs text-muted-foreground">
                Queries the agent ran without attaching them to a hypothesis.
              </p>
            </header>
            {unattached.map((query) => (
              <TriageQueryCell
                key={query.id}
                query={query}
                observations={caseObservations}
                caseObservations={caseObservations}
              />
            ))}
          </>
        )}
      </div>
      {dialog}
    </div>
  )
}

interface NavStep {
  key: string
  title: string
  href: string
}

function NavButton({
  selected,
  onSelect,
  icon,
  title,
  steps,
  depth = 0,
}: {
  selected: boolean
  onSelect: () => void
  icon: ReactNode
  title: string
  /** The step titles listed under the entry while it is selected. */
  steps: NavStep[]
  depth?: number
}) {
  return (
    <div data-depth={depth}>
      <button
        type="button"
        aria-current={selected ? "true" : undefined}
        onClick={onSelect}
        className={cn(
          "flex w-full items-start gap-2 rounded-md py-1.5 pr-2 text-left text-xs leading-4 hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
          selected && "bg-muted font-medium"
        )}
        style={{ paddingLeft: 8 + depth * DEPTH_INDENT_PX }}
      >
        {icon}
        <span className="line-clamp-2 min-w-0" title={title}>
          {title}
        </span>
      </button>
      {selected && steps.length > 0 ? (
        <ol
          className="flex flex-col py-0.5"
          style={{ paddingLeft: 30 + depth * DEPTH_INDENT_PX }}
        >
          {steps.map((step) => (
            <li key={step.key}>
              <a
                href={step.href}
                className="line-clamp-2 rounded-sm py-1 pr-2 text-xs text-muted-foreground hover:text-foreground"
                title={step.title}
              >
                {step.title}
              </a>
            </li>
          ))}
        </ol>
      ) : null}
    </div>
  )
}

/** Observations of a hypothesis that do not cite one of its queries. */
function unlinkedObservations(hypothesis: HypothesisRead): ObservationRead[] {
  const queryIds = new Set((hypothesis.queries ?? []).map((query) => query.id))
  return hypothesisObservations(hypothesis).filter(
    (observation) =>
      !observation.query_id || !queryIds.has(observation.query_id)
  )
}

function HypothesisNavItem({
  hypothesis,
  selected,
  onSelect,
}: {
  hypothesis: HypothesisRead
  selected: boolean
  onSelect: () => void
}) {
  const StatusIcon = STATUS_ICONS[hypothesis.status]
  const steps: NavStep[] = (hypothesis.queries ?? []).map((query) => ({
    key: query.id,
    title: query.title || "Query",
    href: `#triage-query-${query.id}`,
  }))
  if (unlinkedObservations(hypothesis).length > 0) {
    steps.push({
      key: "observations",
      title: "Observations",
      href: `#triage-observations-${hypothesis.id}`,
    })
  }
  return (
    <NavButton
      selected={selected}
      onSelect={onSelect}
      depth={hypothesis.depth}
      icon={
        <StatusIcon
          className={cn(
            "size-3.5 shrink-0",
            STATUS_ICON_CLASS[hypothesis.status]
          )}
          aria-label={HYPOTHESIS_STATUS_LABELS[hypothesis.status]}
        />
      }
      title={hypothesis.title}
      steps={steps}
    />
  )
}

function HypothesisDetail({
  hypothesis,
  caseObservations,
  cardTitle,
}: {
  hypothesis: HypothesisRead
  /** Every observation on the case: the engine dedupes across hypotheses. */
  caseObservations: readonly ObservationRead[]
  cardTitle: string | undefined
}) {
  const SourceIcon =
    hypothesis.source === "agent" ? MousePointerClickIcon : UserIcon
  const observations = hypothesisObservations(hypothesis)
  const queries = hypothesis.queries ?? []
  const unlinked = unlinkedObservations(hypothesis)
  return (
    <>
      <header className="flex flex-col gap-1.5">
        <h3 className="text-sm font-medium">{hypothesis.title}</h3>
        {hypothesis.statement ? (
          <p className="text-xs text-muted-foreground">
            {hypothesis.statement}
          </p>
        ) : null}
        <div className="flex flex-wrap items-center gap-1">
          <Badge variant="outline" className={BADGE_CLASS}>
            {HYPOTHESIS_KIND_LABELS[hypothesis.kind]}
          </Badge>
          <Badge variant="outline" className={BADGE_CLASS}>
            {HYPOTHESIS_STATUS_LABELS[hypothesis.status]}
          </Badge>
          <Badge variant="outline" className={cn(BADGE_CLASS, "gap-1")}>
            <SourceIcon className="size-3" />
            {hypothesis.source === "agent" ? "Agent" : "Analyst"}
          </Badge>
          {hypothesis.mitre_tactic ? (
            <Badge variant="outline" className={BADGE_CLASS}>
              {MITRE_TACTIC_LABELS[hypothesis.mitre_tactic]}
            </Badge>
          ) : null}
          {hypothesis.mitre_technique ? (
            <Badge variant="outline" className={cn(BADGE_CLASS, "font-mono")}>
              {hypothesis.mitre_technique}
            </Badge>
          ) : null}
          {hypothesis.card_id ? (
            <Badge variant="outline" className={cn(BADGE_CLASS, "gap-1")}>
              <ConeIcon className="size-3" />
              {cardTitle ?? "Known hypothesis"}
            </Badge>
          ) : null}
        </div>
      </header>
      {queries.map((query) => (
        <TriageQueryCell
          key={query.id}
          query={query}
          observations={observations}
          caseObservations={caseObservations}
        />
      ))}
      {unlinked.length > 0 ? (
        <section
          aria-label="Observations"
          id={`triage-observations-${hypothesis.id}`}
        >
          <h4 className="mb-2 text-xs text-muted-foreground">Observations</h4>
          <ul className="flex flex-col gap-1.5">
            {unlinked.map((observation) => (
              <ObservationItem
                key={observation.id}
                observation={observation}
                siblings={caseObservations}
              />
            ))}
          </ul>
        </section>
      ) : null}
      {queries.length === 0 && observations.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          No queries or observations are recorded for this hypothesis yet.
        </p>
      ) : null}
    </>
  )
}
