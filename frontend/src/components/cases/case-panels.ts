import {
  Activity,
  AlignLeft,
  Braces,
  Info,
  Lightbulb,
  ListChecks,
  ListTree,
  type LucideIcon,
  MessageSquare,
  MousePointerClick,
  Paperclip,
  Table2,
} from "lucide-react"

/**
 * Ordered keys for the case panel switcher. `rows` is the Tables panel — the
 * value is live in shared case URLs and chat artifact URLs, so it stays `rows`.
 */
/** Query parameter naming the session the Agent sessions panel opens on. */
export const CASE_AGENT_SESSION_PARAM = "session"

export const CASE_PANEL_KEYS = [
  "description",
  "comments",
  "tasks",
  "attachments",
  "sub-cases",
  "rows",
  "payload",
  "activity",
  "agent-sessions",
  "hypotheses",
] as const

/** One key from {@link CASE_PANEL_KEYS}. */
export type CasePanelKey = (typeof CASE_PANEL_KEYS)[number]

/** Embedded/preview-only panel key holding Timestamps, Properties, Tasks summary, and Fields. */
export const CASE_PROPERTIES_PANEL_KEY = "properties" as const

/** Key for the preview-only Properties panel. */
export type CasePropertiesPanelKey = typeof CASE_PROPERTIES_PANEL_KEY

/** Any panel key that can be active in the switcher, including preview-only Properties. */
export type CaseActivePanelKey = CasePanelKey | CasePropertiesPanelKey

/** Panel shown when `?tab=` is absent, unrecognized, or entitlement-locked. */
export const DEFAULT_CASE_PANEL: CasePanelKey = "description"

/** Static definition of one switcher panel (route or preview-only). */
export interface CaseActivePanelDefinition<
  K extends CaseActivePanelKey = CaseActivePanelKey,
> {
  key: K
  label: string
  icon: LucideIcon
  /**
   * Digit shortcut matching the panel's display position (`0` for the
   * preview-only Properties tab, `1`–`9` for route panels). Never derived
   * from the visible button list, so an entitlement-locked panel never
   * renumbers the others. Hypotheses has none: every digit was already taken
   * and digits never renumber.
   */
  shortcut?: number
}

/** Static definition of one route switcher panel. */
export type CasePanelDefinition = CaseActivePanelDefinition<CasePanelKey>

/** Preview-only Properties tab definition (shortcut `0`), shown before Description. */
export const CASE_PROPERTIES_PANEL: CaseActivePanelDefinition<CasePropertiesPanelKey> =
  {
    key: CASE_PROPERTIES_PANEL_KEY,
    label: "Properties",
    icon: Info,
    shortcut: 0,
  }

/** Panel definitions in display order. */
export const CASE_PANELS: readonly CasePanelDefinition[] = [
  { key: "description", label: "Description", icon: AlignLeft, shortcut: 1 },
  { key: "comments", label: "Comments", icon: MessageSquare, shortcut: 2 },
  { key: "tasks", label: "Tasks", icon: ListChecks, shortcut: 3 },
  { key: "attachments", label: "Attachments", icon: Paperclip, shortcut: 4 },
  { key: "sub-cases", label: "Sub-cases", icon: ListTree, shortcut: 5 },
  { key: "rows", label: "Tables", icon: Table2, shortcut: 6 },
  { key: "payload", label: "Payload", icon: Braces, shortcut: 7 },
  { key: "activity", label: "Activity", icon: Activity, shortcut: 8 },
  {
    key: "agent-sessions",
    label: "Agent sessions",
    icon: MousePointerClick,
    shortcut: 9,
  },
  { key: "hypotheses", label: "Hypotheses", icon: Lightbulb },
]

/**
 * Panels that can also show the case comments below their content, per the
 * workspace `case_comment_tabs` setting. Comments always shows them; Agent
 * sessions owns its full-height transcript, so it has no room below.
 */
export const CASE_COMMENT_TAB_KEYS = [
  "description",
  "tasks",
  "attachments",
  "sub-cases",
  "rows",
  "payload",
  "activity",
] as const satisfies readonly CasePanelKey[]

/** One key from {@link CASE_COMMENT_TAB_KEYS}. */
export type CaseCommentTabKey = (typeof CASE_COMMENT_TAB_KEYS)[number]

/**
 * Whether `panel` shows the case comments, given the workspace's
 * `case_comment_tabs` setting (unset means the Comments tab only).
 */
export function panelShowsComments(
  panel: CasePanelKey,
  commentTabs: readonly string[] | null | undefined
): boolean {
  if (panel === "comments") {
    return true
  }
  return commentTabs?.includes(panel) ?? false
}

/**
 * Parses a raw `?tab=` value into a panel key. Returns `null` when the value
 * is missing or unrecognized.
 */
export function parseCasePanelKey(
  value: string | null | undefined
): CasePanelKey | null {
  if (!value) {
    return null
  }
  if ((CASE_PANEL_KEYS as readonly string[]).includes(value)) {
    return value as CasePanelKey
  }
  return null
}

/**
 * Parses a raw tab key for embedded/preview mode, accepting `"properties"` in
 * addition to all route {@link CASE_PANEL_KEYS}.
 */
export function parseCaseEmbeddedPanelKey(
  value: string | null | undefined
): CaseActivePanelKey | null {
  if (value === CASE_PROPERTIES_PANEL_KEY) {
    return CASE_PROPERTIES_PANEL_KEY
  }
  return parseCasePanelKey(value)
}

/** DOM id for a panel's `role="tab"` button. */
export function casePanelTabId(
  idPrefix: string,
  key: CaseActivePanelKey
): string {
  return `${idPrefix}-tab-${key}`
}

/** DOM id for the `role="tabpanel"` container a tab controls. */
export function casePanelPanelId(
  idPrefix: string,
  key: CaseActivePanelKey
): string {
  return `${idPrefix}-panel-${key}`
}
