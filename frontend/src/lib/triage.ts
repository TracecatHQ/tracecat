import type {
  AssessmentRead,
  CaseSeverity,
  Citation,
  CitationType,
  EvidenceLevel,
  HypothesisKind,
  HypothesisRead,
  HypothesisStatus,
  MitreTactic,
  TriageStatus,
} from "@/client"

/** How an assessed fact bears on the case: its stance and the hypothesis kind. */
export type ObservationDirection =
  | "supports_malicious"
  | "supports_benign"
  | "refutes"
  | "neutral"

/**
 * One fact as assessed against one hypothesis, flattened for display. The
 * MITRE tactic and technique are the hypothesis's.
 */
export interface ObservationRead {
  /** The assessment's ID. */
  id: string
  hypothesis_id: string
  /** The fact's neutral statement. */
  summary: string
  direction: ObservationDirection
  level: EvidenceLevel
  mitre_tactic: MitreTactic | null
  mitre_technique: string | null
  citation: Citation
  cited: boolean
  counted: boolean
  query_id: string | null
  query_row_index: number | null
}

function observationDirection(
  assessment: AssessmentRead,
  kind: HypothesisKind
): ObservationDirection {
  if (assessment.stance !== "supports") {
    return assessment.stance
  }
  return kind === "benign" ? "supports_benign" : "supports_malicious"
}

/** The facts assessed against a hypothesis, flattened for display. */
export function hypothesisObservations(
  hypothesis: HypothesisRead
): ObservationRead[] {
  return (hypothesis.assessments ?? []).map((assessment) => ({
    id: assessment.id,
    hypothesis_id: assessment.hypothesis_id,
    summary: assessment.fact.statement,
    direction: observationDirection(assessment, hypothesis.kind),
    level: assessment.level,
    mitre_tactic: hypothesis.mitre_tactic,
    mitre_technique: hypothesis.mitre_technique,
    citation: assessment.fact.citation,
    cited: assessment.fact.cited,
    counted: assessment.counted ?? false,
    query_id: assessment.fact.query_id ?? null,
    query_row_index: assessment.fact.query_row_index ?? null,
  }))
}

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

/** Levels a known hypothesis or an observation can have, weakest first. */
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

/** Display labels for the direction of an observation. */
export const OBSERVATION_DIRECTION_LABELS: Record<
  ObservationDirection,
  string
> = {
  supports_malicious: "Supports malicious",
  supports_benign: "Supports benign",
  refutes: "Refutes hypothesis",
  neutral: "Neutral",
}

/** Display labels for where an observation's evidence lives. */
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

/**
 * Why the engine left an observation out of the score, or `null` when it
 * counted. The engine drops uncited evidence, repeated citations, and all but
 * the strongest observation per tactic and direction.
 */
export function uncountedReason(
  observation: ObservationRead,
  siblings: readonly ObservationRead[]
): string | null {
  if (observation.counted) {
    return null
  }
  if (!observation.cited) {
    return "Not counted: no cited evidence"
  }
  if (
    observation.direction === "refutes" ||
    observation.direction === "neutral"
  ) {
    return "Not counted: only support moves the score"
  }
  const duplicate = siblings.some(
    (other) =>
      other.id !== observation.id &&
      other.counted &&
      other.citation.type === observation.citation.type &&
      other.citation.ref === observation.citation.ref
  )
  if (duplicate) {
    return "Not counted: same citation already counted"
  }
  return "Not counted: a stronger observation covers this tactic"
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
