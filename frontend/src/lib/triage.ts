import type {
  CaseSeverity,
  CitationType,
  CoverageGap,
  EvidenceDirection,
  EvidenceLevel,
  EvidenceRead,
  EvidenceStance,
  FactRead,
  HypothesisKind,
  HypothesisRead,
  HypothesisStatus,
  IntentRead,
  MitreTactic,
  TriageQueryRead,
  TriageStatus,
} from "@/client"

/** Basis points in 100%. Triage probabilities are integers from 0 to this. */
export const BPS_SCALE = 10_000

/** Shown in place of a ratio whose denominator is zero. */
export const EMPTY_VALUE = "-"

/** Default prior that a case of each severity is malicious, in basis points. */
export const DEFAULT_SEVERITY_PRIORS_BPS: Record<CaseSeverity, number> = {
  unknown: 500,
  informational: 100,
  low: 200,
  medium: 500,
  high: 1_000,
  critical: 2_000,
  fatal: 2_000,
  other: 500,
}

/** Severities in the order the prior inputs list them. */
export const TRIAGE_SEVERITY_ORDER: readonly CaseSeverity[] = [
  "informational",
  "low",
  "medium",
  "high",
  "critical",
  "fatal",
  "unknown",
  "other",
]

/** Levels a known hypothesis or evidence can have, weakest first. */
export const EVIDENCE_LEVELS: readonly EvidenceLevel[] = [
  "informational",
  "low",
  "medium",
  "high",
  "critical",
  "decisive",
]

/** Display labels for evidence levels. */
export const EVIDENCE_LEVEL_LABELS: Record<EvidenceLevel, string> = {
  informational: "Informational",
  low: "Low",
  medium: "Medium",
  high: "High",
  critical: "Critical",
  decisive: "Decisive",
}

/** Display labels for the side of the verdict a hypothesis argues for. */
export const HYPOTHESIS_KIND_LABELS: Record<HypothesisKind, string> = {
  malicious: "Malicious",
  benign: "Benign",
}

/** Display labels for hypothesis statuses. */
export const HYPOTHESIS_STATUS_LABELS: Record<HypothesisStatus, string> = {
  open: "Open",
  supported: "Supported",
  refuted: "Refuted",
  inconclusive: "Inconclusive",
}

/** Display labels for triage run statuses. */
export const TRIAGE_STATUS_LABELS: Record<TriageStatus, string> = {
  pending: "Queued",
  running: "Working",
  completed: "Completed",
  failed: "Failed",
}

/** Display labels for how a fact bears on a hypothesis. */
export const EVIDENCE_STANCE_LABELS: Record<EvidenceStance, string> = {
  supports: "Supports",
  refutes: "Refutes",
  neutral: "Neutral",
}

/** Display labels for the side of the case score a counted evidence moved. */
export const EVIDENCE_DIRECTION_LABELS: Record<EvidenceDirection, string> = {
  malicious: "Counted toward malicious",
  benign: "Counted toward benign",
}

/** Said of refuting and neutral evidence: they inform the hypothesis only. */
export const NO_SCORE_EFFECT_LABEL = "Does not affect case score"

/** Said of a step whose completed query returned no rows. */
export const NOT_FOUND_LABEL = "Not found in this query"

/** Why a malicious hypothesis still blocks a benign verdict. */
export const COVERAGE_GAP_LABELS: Record<CoverageGap, string> = {
  open: "Still open",
  not_checked: "No completed check",
}

/** Display labels for where a fact's evidence lives. */
export const CITATION_TYPE_LABELS: Record<CitationType, string> = {
  payload_path: "Payload",
  linked_row: "Linked row",
  query_result: "Query result",
}

/** Display labels for MITRE ATT&CK tactics. */
export const MITRE_TACTIC_LABELS: Record<MitreTactic, string> = {
  reconnaissance: "Reconnaissance",
  resource_development: "Resource development",
  initial_access: "Initial access",
  execution: "Execution",
  persistence: "Persistence",
  privilege_escalation: "Privilege escalation",
  stealth: "Stealth",
  defense_impairment: "Defense impairment",
  credential_access: "Credential access",
  discovery: "Discovery",
  lateral_movement: "Lateral movement",
  collection: "Collection",
  command_and_control: "Command and control",
  exfiltration: "Exfiltration",
  impact: "Impact",
}

/**
 * Formats basis points as a percentage, such as `9480` to `94.8%`.
 * Returns `-` for a missing value.
 */
export function formatBps(
  bps: number | null | undefined,
  fractionDigits = 1
): string {
  if (bps === null || bps === undefined || !Number.isFinite(bps)) {
    return EMPTY_VALUE
  }
  const percent = (bps / BPS_SCALE) * 100
  return `${Number(percent.toFixed(fractionDigits))}%`
}

/** Converts basis points to the percent number shown in an input. */
export function bpsToPercent(bps: number): number {
  return Number(((bps / BPS_SCALE) * 100).toFixed(2))
}

/**
 * Parses a percent typed by a user into basis points. Returns `null` when the
 * text is not a number from 0 to 100.
 */
export function percentToBps(value: string): number | null {
  const trimmed = value.trim().replace(/%$/, "").trim()
  if (trimmed === "") {
    return null
  }
  const percent = Number(trimmed)
  if (!Number.isFinite(percent) || percent < 0 || percent > 100) {
    return null
  }
  return Math.round((percent / 100) * BPS_SCALE)
}

/** Whether a triage run is still queued or working, so the UI should poll. */
export function isTriageActive(
  status: TriageStatus | null | undefined
): boolean {
  return status === "pending" || status === "running"
}

/** One fact as read against one hypothesis. */
export interface FactReading {
  evidence: EvidenceRead
  hypothesis: HypothesisRead
}

/**
 * Every evidence on a case, grouped by the fact it reads. A fact with more
 * than one reading is shared between hypotheses.
 */
export function factReadings(
  hypotheses: readonly HypothesisRead[]
): Map<string, FactReading[]> {
  const readings = new Map<string, FactReading[]>()
  for (const hypothesis of hypotheses) {
    for (const evidence of hypothesis.evidence ?? []) {
      const existing = readings.get(evidence.fact_id) ?? []
      readings.set(evidence.fact_id, [...existing, { evidence, hypothesis }])
    }
  }
  return readings
}

/** What evidence did to the case score. */
export interface EvidenceScoreEffect {
  counted: boolean
  label: string
}

/**
 * What evidence did to the case score, in words. Only support for a
 * cited fact moves the score, a fact counts once, and each tactic counts once
 * per side.
 *
 * @param reading The evidence and its hypothesis.
 * @param readings Every reading of the same fact on the case.
 */
export function evidenceScoreEffect(
  reading: FactReading,
  readings: readonly FactReading[]
): EvidenceScoreEffect {
  const { evidence, hypothesis } = reading
  if (evidence.counted) {
    const direction = evidence.counted_direction ?? hypothesis.kind
    return { counted: true, label: EVIDENCE_DIRECTION_LABELS[direction] }
  }
  if (evidence.stance !== "supports") {
    return { counted: false, label: NO_SCORE_EFFECT_LABEL }
  }
  if (!evidence.fact.cited) {
    return { counted: false, label: "Not counted: cited evidence is gone" }
  }
  const others = readings.filter((other) => other.evidence.id !== evidence.id)
  const countedElsewhere = others.find((other) => other.evidence.counted)
  if (countedElsewhere) {
    return {
      counted: false,
      label: `Not counted: counted under ${countedElsewhere.hypothesis.title}`,
    }
  }
  const supportsOtherSide = others.some(
    (other) =>
      other.evidence.stance === "supports" &&
      other.hypothesis.kind !== hypothesis.kind
  )
  if (supportsOtherSide) {
    return {
      counted: false,
      label: "Not counted: the fact also supports the other side",
    }
  }
  return {
    counted: false,
    label: "Not counted: a stronger fact covers this tactic",
  }
}

/**
 * One step of an investigation: the intent stated before a check, the queries
 * run for it, and the facts recorded from them. A query run without an intent
 * is a step of its own.
 */
export interface InvestigationStep {
  key: string
  intent: IntentRead | null
  queries: TriageQueryRead[]
  /** Facts recorded from the step, in the order they were recorded. */
  facts: FactRead[]
  createdAt: string
}

/** The title of a step: the intent's question, or the query's title. */
export function stepTitle(step: InvestigationStep): string {
  return step.intent?.question || step.queries[0]?.title || "Query"
}

/**
 * Builds the steps of one hypothesis, or of the exploratory checks, oldest
 * first.
 *
 * @param intents The intents of the hypothesis (or the exploratory ones).
 * @param queries The queries attached to the hypothesis (or to none).
 * @param caseQueries Every query on the case, to find the ones an intent ran.
 * @param caseFacts Every fact on the case.
 */
export function investigationSteps({
  intents,
  queries,
  caseQueries,
  caseFacts,
}: {
  intents: readonly IntentRead[]
  queries: readonly TriageQueryRead[]
  caseQueries: readonly TriageQueryRead[]
  caseFacts: readonly FactRead[]
}): InvestigationStep[] {
  const intentIds = new Set(intents.map((intent) => intent.id))
  const steps: InvestigationStep[] = intents.map((intent) => ({
    key: `intent-${intent.id}`,
    intent,
    queries: caseQueries.filter((query) => query.intent_id === intent.id),
    facts: [],
    createdAt: intent.created_at,
  }))
  for (const query of queries) {
    if (query.intent_id && intentIds.has(query.intent_id)) {
      continue
    }
    steps.push({
      key: `query-${query.id}`,
      intent: null,
      queries: [query],
      facts: [],
      createdAt: query.created_at,
    })
  }
  for (const step of steps) {
    const queryIds = new Set(step.queries.map((query) => query.id))
    step.facts = caseFacts.filter(
      (fact) =>
        (step.intent !== null && fact.intent_id === step.intent.id) ||
        (fact.query_id ? queryIds.has(fact.query_id) : false)
    )
  }
  return steps.sort((a, b) => a.createdAt.localeCompare(b.createdAt))
}

/** Narrows a string to a key of `record`, for values read back from a select. */
export function isKeyOf<T extends object>(
  record: T,
  key: PropertyKey
): key is keyof T {
  return Object.hasOwn(record, key)
}

/**
 * Orders hypotheses as a tree: each parent is followed by its children, and
 * siblings keep the order the API returned them in. A hypothesis whose parent
 * is missing is treated as a root.
 */
export function orderHypothesisTree<
  T extends { id: string; parent_id?: string | null },
>(hypotheses: readonly T[]): T[] {
  const ids = new Set(hypotheses.map((hypothesis) => hypothesis.id))
  const children = new Map<string | null, T[]>()
  for (const hypothesis of hypotheses) {
    const parentId =
      hypothesis.parent_id && ids.has(hypothesis.parent_id)
        ? hypothesis.parent_id
        : null
    children.set(parentId, [...(children.get(parentId) ?? []), hypothesis])
  }
  const ordered: T[] = []
  const visited = new Set<string>()
  function visit(parentId: string | null) {
    for (const hypothesis of children.get(parentId) ?? []) {
      if (visited.has(hypothesis.id)) {
        continue
      }
      visited.add(hypothesis.id)
      ordered.push(hypothesis)
      visit(hypothesis.id)
    }
  }
  visit(null)
  return ordered
}

/**
 * Formats a duration in seconds with its two largest units, e.g. "1m 42s".
 * Returns "-" when there is no duration.
 */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return EMPTY_VALUE
  }
  const total = Math.max(0, Math.round(seconds))
  const days = Math.floor(total / 86_400)
  const hours = Math.floor((total % 86_400) / 3_600)
  const minutes = Math.floor((total % 3_600) / 60)
  const rest = total % 60
  if (days > 0) {
    return `${days}d ${hours}h`
  }
  if (hours > 0) {
    return `${hours}h ${minutes}m`
  }
  if (minutes > 0) {
    return `${minutes}m ${rest}s`
  }
  return `${rest}s`
}

/**
 * Whether an active triage run is a re-run. The run count rises when a run
 * starts, so a first run that is working already counts one.
 */
export function isTriageRerun(
  status: TriageStatus | null | undefined,
  runCount: number
): boolean {
  if (status === "running") {
    return runCount > 1
  }
  return status === "pending" && runCount > 0
}
