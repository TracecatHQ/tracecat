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
  TriangleAlertIcon,
  UserIcon,
} from "lucide-react"
import { type ReactNode, useState } from "react"
import type {
  EvidenceRead,
  FactRead,
  HypothesisRead,
  HypothesisStatus,
  IntentStatus,
  TriageQueryRead,
} from "@/client"
import { AddHypothesisDialog } from "@/components/cases/add-hypothesis-dialog"
import {
  getCategoryTextClass,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import { FactItem } from "@/components/cases/triage-fact-item"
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
  COVERAGE_GAP_LABELS,
  type FactReading,
  factReadings,
  HYPOTHESIS_KIND_LABELS,
  HYPOTHESIS_STATUS_LABELS,
  type InvestigationStep,
  investigationSteps,
  isTriageActive,
  isTriageRerun,
  MITRE_TACTIC_LABELS,
  NO_SCORE_EFFECT_LABEL,
  NOT_FOUND_LABEL,
  orderHypothesisTree,
  stepTitle,
} from "@/lib/triage"
import { cn } from "@/lib/utils"

/** Left padding added per level of the hypothesis tree, in pixels. */
const DEPTH_INDENT_PX = 12

/** Selects the checks the agent ran without attaching them to a hypothesis. */
const EXPLORATORY_KEY = "exploratory"

const EXPLORATORY_TITLE = "Exploratory checks"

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

const OTHER_FACTS_TITLE = "Other facts"

const INTENT_STATUS_LABELS: Record<IntentStatus, string> = {
  pending: "Not run yet",
  completed: "Completed",
  failed: "Failed",
}

const INTENT_EMPTY_NOTES: Record<IntentStatus, string> = {
  pending: "No query has run for this step yet.",
  completed: "No query or fact is recorded for this step.",
  failed: "This step failed before a query result was stored.",
}

const BADGE_CLASS = "h-5 px-1.5 text-[11px] font-normal text-muted-foreground"

/** Props for {@link CaseHypothesesPanel}. */
export interface CaseHypothesesPanelProps {
  caseId: string
  workspaceId: string
}

/**
 * The Hypotheses tab of a case: the hypotheses on the left, and for the
 * selected one its investigation steps in order: what the agent set out to
 * check, the query it ran, and the facts recorded from the result with how
 * each weighs on the hypothesis. Analysts can add a hypothesis, which re-runs triage. The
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
  const caseFacts = [...(caseTriage?.facts ?? [])]
  for (const hypothesis of hypotheses) {
    for (const { fact } of hypothesis.evidence ?? []) {
      if (!caseFacts.some((known) => known.id === fact.id)) {
        caseFacts.push(fact)
      }
    }
  }
  const caseQueries = [
    ...hypotheses.flatMap((hypothesis) => hypothesis.queries ?? []),
    ...(caseTriage?.queries ?? []),
  ]
  const intents = caseTriage?.intents ?? []
  const readings = factReadings(hypotheses)
  const stepsByHypothesis = new Map(
    hypotheses.map((hypothesis) => [
      hypothesis.id,
      investigationSteps({
        intents: intents.filter(
          (intent) => intent.hypothesis_id === hypothesis.id
        ),
        queries: hypothesis.queries ?? [],
        caseQueries,
        caseFacts,
      }),
    ])
  )
  const exploratory = investigationSteps({
    intents: intents.filter((intent) => intent.hypothesis_id === null),
    queries: caseTriage?.queries ?? [],
    caseQueries,
    caseFacts,
  })
  // A run in progress has not finished testing, so nothing is held back yet.
  const untested = isTriageActive(caseTriage?.status)
    ? []
    : (caseTriage?.untested_malicious ?? [])
  const untestedIds = new Set(untested.map((gap) => gap.hypothesis_id))
  const cards = cardsPage?.items ?? []
  const cardTitles = new Map(cards.map((card) => [card.id, card.title]))
  const selected =
    hypotheses.find((hypothesis) => hypothesis.id === selectedKey) ?? null
  const showExploratory =
    exploratory.length > 0 &&
    (selectedKey === EXPLORATORY_KEY || hypotheses.length === 0)
  const shown = showExploratory ? null : (selected ?? hypotheses[0] ?? null)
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
    let activeLabel = "Triage is running"
    if (caseTriage.status === "pending") {
      activeLabel = "Triage is queued"
    } else if (isTriageRerun(caseTriage.status, caseTriage.run_count)) {
      activeLabel = "Triage is re-running"
    }
    triageNote = (
      <p
        role="status"
        className="mb-1 flex items-center gap-2 px-2 py-1 text-xs text-muted-foreground"
      >
        <TriageStatusIcon status={caseTriage.status} />
        {activeLabel}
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

  if (hypotheses.length === 0 && exploratory.length === 0) {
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
            steps={stepsByHypothesis.get(hypothesis.id) ?? []}
            selected={shown?.id === hypothesis.id}
            untested={untestedIds.has(hypothesis.id)}
            onSelect={() => setSelectedKey(hypothesis.id)}
          />
        ))}
        {exploratory.length > 0 ? (
          <NavButton
            selected={showExploratory}
            onSelect={() => setSelectedKey(EXPLORATORY_KEY)}
            icon={
              <DatabaseIcon className="size-3.5 shrink-0 text-muted-foreground" />
            }
            title={EXPLORATORY_TITLE}
            steps={exploratory.map(navStep)}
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
        {untested.length > 0 ? (
          <section
            aria-label="Untested malicious hypotheses"
            className="flex flex-col gap-1.5 border-b pb-5 text-xs"
          >
            <h3 className="flex items-center gap-2 font-medium">
              <UntestedIcon />
              No benign verdict yet
            </h3>
            <p className="text-muted-foreground">
              {untested.length === 1
                ? "A malicious hypothesis is untested, so the case cannot be called benign."
                : `${untested.length} malicious hypotheses are untested, so the case cannot be called benign.`}
            </p>
            <ul className="flex flex-col">
              {untested.map((gap) => (
                <li key={gap.hypothesis_id}>
                  <button
                    type="button"
                    onClick={() => setSelectedKey(gap.hypothesis_id)}
                    className="-mx-2 flex max-w-full items-baseline gap-2 rounded-md px-2 py-1 text-left hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                  >
                    <span className="min-w-0 truncate">{gap.title}</span>
                    <span className="shrink-0 text-muted-foreground">
                      {COVERAGE_GAP_LABELS[gap.reason]}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </section>
        ) : null}
        {shown ? (
          <HypothesisDetail
            hypothesis={shown}
            steps={stepsByHypothesis.get(shown.id) ?? []}
            readings={readings}
            caseQueries={caseQueries}
            cardTitle={
              shown.card_id ? cardTitles.get(shown.card_id) : undefined
            }
          />
        ) : (
          <>
            <header className="flex flex-col gap-1">
              <h3 className="text-sm font-medium">{EXPLORATORY_TITLE}</h3>
              <p className="text-xs text-muted-foreground">
                Checks the agent ran without attaching them to a hypothesis.
              </p>
            </header>
            {exploratory.map((step, index) => (
              <StepSection
                key={step.key}
                step={step}
                number={index + 1}
                readings={readings}
              />
            ))}
          </>
        )}
      </div>
      {dialog}
    </div>
  )
}

/** Marks a malicious hypothesis that still blocks a benign verdict. */
function UntestedIcon({ className }: { className?: string }) {
  return (
    <TriangleAlertIcon
      aria-label="Untested"
      className={cn(
        "size-3.5 shrink-0",
        getCategoryTextClass(SEVERITIES.medium.color),
        className
      )}
    />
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
  trailing,
  steps,
  depth = 0,
}: {
  selected: boolean
  onSelect: () => void
  icon: ReactNode
  title: string
  /** A mark at the trailing edge of the entry. */
  trailing?: ReactNode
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
        {trailing ? (
          <span className="ml-auto pl-1 pt-px">{trailing}</span>
        ) : null}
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

/** The entry for a step in the list under the selected hypothesis. */
function navStep(step: InvestigationStep): NavStep {
  return {
    key: step.key,
    title: stepTitle(step),
    href: `#triage-step-${step.key}`,
  }
}

/** Evidence of a hypothesis whose fact is not under one of its steps. */
function otherEvidence(
  hypothesis: HypothesisRead,
  steps: readonly InvestigationStep[]
): EvidenceRead[] {
  const stepFactIds = new Set(
    steps.flatMap((step) => step.facts.map((fact) => fact.id))
  )
  return (hypothesis.evidence ?? []).filter(
    (evidence) => !stepFactIds.has(evidence.fact_id)
  )
}

/** Where a fact was cited from, when a query result says it better than the raw citation. */
function factSourceLabel(
  fact: FactRead,
  caseQueries: readonly TriageQueryRead[]
): string | undefined {
  if (typeof fact.query_row_index !== "number") {
    return undefined
  }
  const row = `Row ${fact.query_row_index + 1}`
  const query = caseQueries.find((candidate) => candidate.id === fact.query_id)
  return query ? `${query.title || "Query"}, ${row.toLowerCase()}` : row
}

function HypothesisNavItem({
  hypothesis,
  steps,
  selected,
  untested,
  onSelect,
}: {
  hypothesis: HypothesisRead
  steps: readonly InvestigationStep[]
  selected: boolean
  /** Whether the hypothesis still blocks a benign verdict. */
  untested: boolean
  onSelect: () => void
}) {
  const StatusIcon = STATUS_ICONS[hypothesis.status]
  const navSteps = steps.map(navStep)
  if (otherEvidence(hypothesis, steps).length > 0) {
    navSteps.push({
      key: "facts",
      title: OTHER_FACTS_TITLE,
      href: `#triage-facts-${hypothesis.id}`,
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
      trailing={untested ? <UntestedIcon /> : undefined}
      steps={navSteps}
    />
  )
}

function HypothesisDetail({
  hypothesis,
  steps,
  readings,
  caseQueries,
  cardTitle,
}: {
  hypothesis: HypothesisRead
  steps: readonly InvestigationStep[]
  /** Every reading on the case by fact, to say which facts are shared. */
  readings: ReadonlyMap<string, FactReading[]>
  caseQueries: readonly TriageQueryRead[]
  cardTitle: string | undefined
}) {
  const SourceIcon =
    hypothesis.source === "agent" ? MousePointerClickIcon : UserIcon
  const others = otherEvidence(hypothesis, steps)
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
      {steps.map((step, index) => (
        <StepSection
          key={step.key}
          step={step}
          number={index + 1}
          hypothesisId={hypothesis.id}
          readings={readings}
        />
      ))}
      {others.length > 0 ? (
        <section
          aria-label={OTHER_FACTS_TITLE}
          id={`triage-facts-${hypothesis.id}`}
          className="flex scroll-mt-4 flex-col gap-1 border-t pt-5"
        >
          <h4 className="text-xs font-medium">{OTHER_FACTS_TITLE}</h4>
          <p className="text-xs text-muted-foreground">
            Facts cited from the case payload, linked rows or another step.
          </p>
          <ul className="flex flex-col divide-y">
            {others.map((evidence) => (
              <FactItem
                key={evidence.id}
                fact={evidence.fact}
                hypothesisId={hypothesis.id}
                readings={readings.get(evidence.fact_id) ?? []}
                sourceLabel={factSourceLabel(evidence.fact, caseQueries)}
              />
            ))}
          </ul>
        </section>
      ) : null}
      {steps.length === 0 && others.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          No steps or facts are recorded for this hypothesis yet.
        </p>
      ) : null}
    </>
  )
}

/**
 * One investigation step: the question and what would support or refute the
 * hypothesis, as stated before the query ran, then each query with its result
 * and the facts recorded from it.
 */
function StepSection({
  step,
  number,
  hypothesisId,
  readings,
}: {
  step: InvestigationStep
  number: number
  /** The hypothesis the step is shown under; none for an exploratory check. */
  hypothesisId?: string
  readings: ReadonlyMap<string, FactReading[]>
}) {
  const { intent, queries } = step
  const queryIds = new Set(queries.map((query) => query.id))
  // Facts recorded from the step that do not point at one of its stored queries.
  const loose = step.facts.filter(
    (fact) => !fact.query_id || !queryIds.has(fact.query_id)
  )
  const title = stepTitle(step)
  const notFound = intent?.outcome === "not_found"
  const renderFacts = (facts: readonly FactRead[], rowLabels: boolean) => (
    <ul aria-label="Facts" className="flex flex-col divide-y">
      {facts.map((fact) => (
        <FactItem
          key={fact.id}
          fact={fact}
          hypothesisId={hypothesisId}
          readings={readings.get(fact.id) ?? []}
          sourceLabel={
            rowLabels && typeof fact.query_row_index === "number"
              ? `Row ${fact.query_row_index + 1}`
              : undefined
          }
        />
      ))}
    </ul>
  )
  return (
    <section
      aria-label={intent ? title : `Step ${number}`}
      id={`triage-step-${step.key}`}
      className="flex scroll-mt-4 flex-col gap-3 border-t pt-5"
    >
      <header className="flex flex-col gap-2">
        <h4 className="flex items-start gap-2 text-xs font-medium">
          {intent ? (
            <TriageStatusIcon
              status={intent.status}
              className="mt-px"
              label={INTENT_STATUS_LABELS[intent.status]}
            />
          ) : null}
          <span>
            <span className="font-normal text-muted-foreground">
              Step {number}
            </span>
            {intent ? ` ${title}` : null}
          </span>
        </h4>
        {intent && (intent.supports_if || intent.refutes_if) ? (
          <dl
            className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs"
            title="Stated before the query ran"
          >
            {intent.supports_if ? (
              <>
                <dt className="text-muted-foreground">Supports if</dt>
                <dd>{intent.supports_if}</dd>
              </>
            ) : null}
            {intent.refutes_if ? (
              <>
                <dt className="text-muted-foreground">Refutes if</dt>
                <dd>{intent.refutes_if}</dd>
              </>
            ) : null}
          </dl>
        ) : null}
      </header>
      {queries.map((query) => {
        const facts = step.facts.filter((fact) => fact.query_id === query.id)
        return (
          <TriageQueryCell key={query.id} query={query} notFound={notFound}>
            {facts.length > 0 ? renderFacts(facts, true) : null}
          </TriageQueryCell>
        )
      })}
      {loose.length > 0 ? renderFacts(loose, false) : null}
      {queries.length === 0 && notFound ? (
        <p className="flex flex-wrap gap-x-2 text-xs">
          <span className="font-medium">{NOT_FOUND_LABEL}</span>
          <span className="text-muted-foreground">{NO_SCORE_EFFECT_LABEL}</span>
        </p>
      ) : null}
      {queries.length === 0 && loose.length === 0 && intent && !notFound ? (
        <p className="text-xs text-muted-foreground">
          {INTENT_EMPTY_NOTES[intent.status]}
        </p>
      ) : null}
    </section>
  )
}
