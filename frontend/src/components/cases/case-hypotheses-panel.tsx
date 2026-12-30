"use client"

import {
  ArrowRightIcon,
  CircleCheckIcon,
  CircleDashedIcon,
  CircleDotIcon,
  CircleHelpIcon,
  CircleXIcon,
  LightbulbIcon,
  type LucideIcon,
  MousePointerClickIcon,
  PlusIcon,
  UserIcon,
} from "lucide-react"
import { useState } from "react"
import type {
  CaseTriageRead,
  HypothesisRead,
  HypothesisStatus,
  ObservationRead,
} from "@/client"
import { AddHypothesisDialog } from "@/components/cases/add-hypothesis-dialog"
import { VERDICTS } from "@/components/cases/case-categories"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import { useCaseTriage } from "@/hooks/use-case-triage"
import { useHypothesisCards } from "@/hooks/use-hypothesis-cards"
import {
  CITATION_TYPE_LABELS,
  EVIDENCE_LEVEL_LABELS,
  formatBps,
  HYPOTHESIS_KIND_LABELS,
  HYPOTHESIS_STATUS_LABELS,
  isTriageActive,
  MITRE_TACTIC_LABELS,
  OBSERVATION_DIRECTION_LABELS,
  orderHypothesisTree,
  TRIAGE_STATUS_LABELS,
  uncountedReason,
} from "@/lib/triage"
import { cn } from "@/lib/utils"

/** Left padding added per level of the hypothesis tree, in pixels. */
const DEPTH_INDENT_PX = 20

/** How many known hypotheses the panel loads to name linked cards. */
const CARD_LOOKUP_LIMIT = 200

const STATUS_ICONS: Record<HypothesisStatus, LucideIcon> = {
  open: CircleDotIcon,
  supported: CircleCheckIcon,
  refuted: CircleXIcon,
  inconclusive: CircleHelpIcon,
}

const BADGE_CLASS = "h-5 px-1.5 text-[11px] font-normal text-muted-foreground"

/** Props for {@link CaseHypothesesPanel}. */
export interface CaseHypothesesPanelProps {
  caseId: string
  workspaceId: string
}

/**
 * The Hypotheses tab of a case: the triage run's status and verdict, the
 * hypothesis tree with the evidence under each, and a form for analysts to
 * add a hypothesis, which re-runs triage.
 */
export function CaseHypothesesPanel({
  caseId,
  workspaceId,
}: CaseHypothesesPanelProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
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
  const caseObservations = hypotheses.flatMap(
    (hypothesis) => hypothesis.observations ?? []
  )
  const cards = cardsPage?.items ?? []
  const cardTitles = new Map(cards.map((card) => [card.id, card.title]))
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

  return (
    <div className="flex flex-col gap-4">
      {caseTriage ? (
        <TriageSummary caseTriage={caseTriage} action={addButton} />
      ) : null}
      {hypotheses.length === 0 ? (
        <ListEmptyState
          icon={LightbulbIcon}
          title="No hypotheses yet"
          description={
            caseTriage
              ? "The triage agent has not recorded a hypothesis for this case."
              : "This case has not been triaged."
          }
        >
          {caseTriage ? null : addButton}
        </ListEmptyState>
      ) : (
        <ul className="flex flex-col divide-y rounded-lg border">
          {hypotheses.map((hypothesis) => (
            <HypothesisItem
              key={hypothesis.id}
              hypothesis={hypothesis}
              caseObservations={caseObservations}
              cardTitle={
                hypothesis.card_id
                  ? cardTitles.get(hypothesis.card_id)
                  : undefined
              }
            />
          ))}
        </ul>
      )}
      <AddHypothesisDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        caseId={caseId}
        workspaceId={workspaceId}
        hypotheses={hypotheses}
        cards={cards.filter((card) => card.enabled !== false)}
      />
    </div>
  )
}

function TriageSummary({
  caseTriage,
  action,
}: {
  caseTriage: CaseTriageRead
  action: React.ReactNode
}) {
  const active = isTriageActive(caseTriage.status)
  const verdict = caseTriage.engine_verdict
    ? VERDICTS[caseTriage.engine_verdict]
    : null
  const VerdictIcon = verdict?.icon ?? CircleDashedIcon
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
        <div className="flex flex-col gap-0.5">
          <span className="text-xs text-muted-foreground">Status</span>
          <span
            className="flex items-center gap-1.5 text-sm font-medium"
            role="status"
          >
            {active ? (
              <Spinner className="size-3.5" role="presentation" aria-hidden />
            ) : null}
            {active && caseTriage.run_count > 0
              ? "Triage is re-running"
              : TRIAGE_STATUS_LABELS[caseTriage.status]}
          </span>
        </div>
        <div className="flex flex-col gap-0.5">
          <span className="text-xs text-muted-foreground">Agent verdict</span>
          <span className="flex items-center gap-1.5 text-sm font-medium">
            <VerdictIcon className="size-3.5 text-muted-foreground" />
            {verdict?.label ?? "No verdict"}
            {caseTriage.confidence_bps !== null ? (
              <span className="tabular-nums text-muted-foreground">
                {formatBps(caseTriage.confidence_bps)} confidence
              </span>
            ) : null}
          </span>
        </div>
        <div className="flex flex-col gap-0.5">
          <span className="text-xs text-muted-foreground">
            Chance it is malicious
          </span>
          <span className="flex items-center gap-1.5 text-sm font-medium tabular-nums">
            <span aria-label="Prior">{formatBps(caseTriage.prior_bps)}</span>
            <ArrowRightIcon className="size-3.5 text-muted-foreground" />
            <span aria-label="Posterior">
              {formatBps(caseTriage.posterior_bps)}
            </span>
          </span>
        </div>
        {caseTriage.auto_closed ? (
          <Badge variant="outline" className={BADGE_CLASS}>
            Auto-closed
          </Badge>
        ) : null}
        <div className="ml-auto">{action}</div>
      </div>
      {caseTriage.status === "failed" && caseTriage.error ? (
        <p role="alert" className="text-xs text-destructive">
          {caseTriage.error}
        </p>
      ) : null}
    </div>
  )
}

function HypothesisItem({
  hypothesis,
  caseObservations,
  cardTitle,
}: {
  hypothesis: HypothesisRead
  /** Every observation on the case: the engine dedupes across hypotheses. */
  caseObservations: readonly ObservationRead[]
  cardTitle: string | undefined
}) {
  const StatusIcon = STATUS_ICONS[hypothesis.status]
  const SourceIcon =
    hypothesis.source === "agent" ? MousePointerClickIcon : UserIcon
  const observations = hypothesis.observations ?? []
  return (
    <li
      className="flex flex-col gap-2 px-3 py-3"
      style={{ paddingLeft: 12 + hypothesis.depth * DEPTH_INDENT_PX }}
      data-depth={hypothesis.depth}
    >
      <div className="flex items-start gap-2">
        <StatusIcon
          className={cn(
            "mt-0.5 size-4 shrink-0 text-muted-foreground",
            hypothesis.status === "supported" && "text-foreground"
          )}
          aria-label={HYPOTHESIS_STATUS_LABELS[hypothesis.status]}
        />
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <span className="text-sm font-medium">{hypothesis.title}</span>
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
                <LightbulbIcon className="size-3" />
                {cardTitle ?? "Known hypothesis"}
              </Badge>
            ) : null}
          </div>
        </div>
      </div>
      {observations.length > 0 ? (
        <ul className="ml-6 flex flex-col gap-1.5">
          {observations.map((observation) => (
            <ObservationItem
              key={observation.id}
              observation={observation}
              siblings={caseObservations}
            />
          ))}
        </ul>
      ) : null}
    </li>
  )
}

function ObservationItem({
  observation,
  siblings,
}: {
  observation: ObservationRead
  siblings: readonly ObservationRead[]
}) {
  const reason = uncountedReason(observation, siblings)
  return (
    <li
      className={cn(
        "flex flex-col gap-1 rounded-md bg-muted/40 px-2.5 py-2 text-xs",
        reason && "opacity-60"
      )}
      data-counted={observation.counted}
    >
      <span
        className={cn(reason && "line-through decoration-muted-foreground/50")}
      >
        {observation.summary}
      </span>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-muted-foreground">
        <span>{OBSERVATION_DIRECTION_LABELS[observation.direction]}</span>
        <span>{EVIDENCE_LEVEL_LABELS[observation.level]}</span>
        <span className="min-w-0 truncate">
          {CITATION_TYPE_LABELS[observation.citation.type]}{" "}
          <span className="font-mono">{observation.citation.ref}</span>
        </span>
        <span className={cn(!reason && "font-medium text-foreground")}>
          {reason ?? "Counted"}
        </span>
      </div>
    </li>
  )
}
