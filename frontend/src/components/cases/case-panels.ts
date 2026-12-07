import {
  Activity,
  AlignLeft,
  Braces,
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
] as const

/** One key from {@link CASE_PANEL_KEYS}. */
export type CasePanelKey = (typeof CASE_PANEL_KEYS)[number]

/** Panel shown when `?tab=` is absent, unrecognized, or entitlement-locked. */
export const DEFAULT_CASE_PANEL: CasePanelKey = "description"

/** Static definition of one switcher panel. */
export interface CasePanelDefinition {
  key: CasePanelKey
  label: string
  icon: LucideIcon
  /**
   * 1-based digit shortcut matching the panel's display position. Never
   * derived from the visible button list, so an entitlement-locked panel never
   * renumbers the others.
   */
  shortcut: number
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

/** DOM id for a panel's `role="tab"` button. */
export function casePanelTabId(idPrefix: string, key: CasePanelKey): string {
  return `${idPrefix}-tab-${key}`
}

/** DOM id for the `role="tabpanel"` container a tab controls. */
export function casePanelPanelId(idPrefix: string, key: CasePanelKey): string {
  return `${idPrefix}-panel-${key}`
}
