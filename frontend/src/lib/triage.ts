import type {
  CaseVerdict,
  EntityRole,
  EntityType,
  HypothesisCardLevel,
  HypothesisKind,
  HypothesisStatus,
  MitreTactic,
  ToolCallStance,
  TriageClass,
  TriageStatus,
} from "@/client"

/** Basis points in 100%. Triage probabilities are integers from 0 to this. */
export const BPS_SCALE = 10_000

/** The verdicts triage can save, in the API's order. */
export const TRIAGE_VERDICTS = [
  "true_positive",
  "suspicious",
  "benign",
  "unknown",
] as const satisfies readonly CaseVerdict[]

/** What the agent's own malicious or benign pick is called. */
export const TRIAGE_CLASS_LABELS: Record<TriageClass, string> = {
  malicious: "Malicious",
  benign: "Benign",
}

/** The saved verdict that always needs an analyst. */
export const ALWAYS_NEEDS_REVIEW_VERDICT: CaseVerdict = "unknown"

/** Needs-review verdicts of a workspace that never changed the setting. */
export const DEFAULT_NEEDS_REVIEW_VERDICTS: readonly CaseVerdict[] = [
  "suspicious",
  "unknown",
]

/** Default confidence cut-off, in basis points. */
export const DEFAULT_MIN_CONFIDENCE_BPS = 9_000

/** Lowest confidence cut-off the API accepts, in basis points. */
export const MIN_CUTOFF_BPS = 5_000

/** Shown in place of a ratio whose denominator is zero. */
export const EMPTY_VALUE = "-"

/** Display labels for the side of the verdict a hypothesis argues for. */
export const HYPOTHESIS_KIND_LABELS: Record<HypothesisKind, string> = {
  malicious: "Malicious",
  benign: "Benign",
}

/** Severity levels for knowledge entries, ordered from lowest to highest. */
export const HYPOTHESIS_CARD_LEVELS: readonly HypothesisCardLevel[] = [
  "informational",
  "low",
  "medium",
  "high",
  "critical",
] as const

/** Display labels for knowledge entry severity levels. */
export const HYPOTHESIS_CARD_LEVEL_LABELS: Record<HypothesisCardLevel, string> =
  {
    informational: "Informational",
    low: "Low",
    medium: "Medium",
    high: "High",
    critical: "Critical",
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

/** Display labels for how a cited tool call bears on a hypothesis. */
export const TOOL_CALL_STANCE_LABELS: Record<ToolCallStance, string> = {
  supports: "Supports",
  refutes: "Refutes",
}

/** Display labels for what an entity of a triaged case is. */
export const ENTITY_TYPE_LABELS: Record<EntityType, string> = {
  host: "Host",
  user: "User",
  ip: "IP",
  domain: "Domain",
  url: "URL",
  email: "Email",
  hash: "Hash",
  file: "File",
  process: "Process",
  other: "Other",
}

/** Display labels for the part an entity plays in the case. */
export const ENTITY_ROLE_LABELS: Record<EntityRole, string> = {
  affected: "Affected",
  attacker: "Attacker",
  related: "Related",
}

/** A prompt-injection signal as words, such as `role_switching` to `role switching`. */
export function formatInjectionSignal(signal: string): string {
  return signal.replaceAll("_", " ")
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

/** Narrows a string to a key of `record`, for values read back from a select. */
export function isKeyOf<T extends object>(
  record: T,
  key: PropertyKey
): key is keyof T {
  return Object.hasOwn(record, key)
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
