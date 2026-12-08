import {
  type CaseDurationChangeAnchor_Output,
  type CaseDurationDefinitionCreate,
  type CaseDurationDefinitionRead,
  type CaseDurationDefinitionUpdate,
  type CaseDurationRead,
  type ChangeValue,
  caseDurationsCreateCaseDurationDefinition,
  caseDurationsDeleteCaseDurationDefinition,
  caseDurationsGetCaseDurationDefinition,
  caseDurationsListCaseDurationDefinitions,
  caseDurationsListCaseDurations,
  caseDurationsUpdateCaseDurationDefinition,
} from "@/client"

export type {
  CaseDurationDefinitionRead,
  CaseDurationDefinitionCreate,
  CaseDurationDefinitionUpdate,
  CaseDurationRead,
}

export async function listCaseDurationDefinitions(
  workspaceId: string
): Promise<CaseDurationDefinitionRead[]> {
  return await caseDurationsListCaseDurationDefinitions({ workspaceId })
}

export async function getCaseDurationDefinition(
  workspaceId: string,
  durationId: string
): Promise<CaseDurationDefinitionRead> {
  return await caseDurationsGetCaseDurationDefinition({
    workspaceId,
    durationId,
  })
}

export async function createCaseDurationDefinition(
  workspaceId: string,
  requestBody: CaseDurationDefinitionCreate
): Promise<CaseDurationDefinitionRead> {
  return await caseDurationsCreateCaseDurationDefinition({
    workspaceId,
    requestBody,
  })
}

export async function updateCaseDurationDefinition(
  workspaceId: string,
  durationId: string,
  requestBody: CaseDurationDefinitionUpdate
): Promise<CaseDurationDefinitionRead> {
  return await caseDurationsUpdateCaseDurationDefinition({
    workspaceId,
    durationId,
    requestBody,
  })
}

export async function deleteCaseDurationDefinition(
  workspaceId: string,
  durationId: string
): Promise<void> {
  await caseDurationsDeleteCaseDurationDefinition({ workspaceId, durationId })
}

export async function listCaseDurations(
  workspaceId: string,
  caseId: string
): Promise<CaseDurationRead[]> {
  return await caseDurationsListCaseDurations({ workspaceId, caseId })
}

export type CaseDurationAnchorRead = CaseDurationDefinitionRead["start_anchor"]

/** Whether an anchor matches a field change rather than an event type. */
export function isChangeAnchor(
  anchor: CaseDurationAnchorRead
): anchor is CaseDurationChangeAnchor_Output {
  return anchor.kind === "change"
}

/** Whether either of a definition's anchors is a change anchor. */
export function hasChangeAnchor(definition: CaseDurationDefinitionRead) {
  return (
    isChangeAnchor(definition.start_anchor) ||
    isChangeAnchor(definition.end_anchor)
  )
}

function formatChangeValues(values: Array<ChangeValue> | null | undefined) {
  if (!values) {
    return "any"
  }
  return values
    .map((value) => (value === null ? "none" : String(value)))
    .join(", ")
}

/** A one-line summary of a change anchor, e.g. "status: new → in_progress". */
export function describeChangeAnchor(
  anchor: CaseDurationChangeAnchor_Output
): string {
  const change = `${formatChangeValues(anchor.from_values)} → ${formatChangeValues(anchor.to_values)}`
  const actor = anchor.actor
  const actorParts = [
    ...(actor?.types ?? []),
    ...(actor?.via ?? []).map((via) => `via ${via}`),
    ...(actor?.overrides_only ? ["overrides only"] : []),
  ]
  const by = actorParts.length > 0 ? ` by ${actorParts.join(", ")}` : ""
  return `${anchor.field}: ${change}${by}`
}
