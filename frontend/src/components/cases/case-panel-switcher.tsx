"use client"

import {
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
  useRef,
} from "react"
import type { CaseTaskRead } from "@/client"
import {
  CASE_PANELS,
  CASE_PROPERTIES_PANEL,
  type CaseActivePanelDefinition,
  type CaseActivePanelKey,
  casePanelPanelId,
  casePanelTabId,
} from "@/components/cases/case-panels"
import { CaseTaskPreviewList } from "@/components/cases/case-task-preview-list"
import { CaseTaskProgressRing } from "@/components/cases/case-task-progress-ring"
import { sortCaseTasksByUrgency } from "@/components/cases/case-task-status"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { Kbd } from "@/components/ui/kbd"
import { parseShortcutKeys } from "@/lib/tiptap-utils"
import { cn } from "@/lib/utils"

/** Completed/total task counts shown on the Tasks button. */
export interface CaseTaskProgress {
  done: number
  total: number
}

/** Props for {@link CasePanelSwitcher}. */
export interface CasePanelSwitcherProps {
  /** Panel whose tab renders selected. */
  activePanel: CaseActivePanelKey
  /** Called with the clicked panel's key. */
  onPanelChange: (panel: CaseActivePanelKey) => void
  /**
   * Unique prefix (from `useId()`) for tab/tabpanel DOM ids, so the case
   * route and an embedded chat artifact instance never collide.
   */
  idPrefix: string
  /** Task counts for the Tasks button ring. Zero total renders the plain icon. */
  taskProgress?: CaseTaskProgress
  /**
   * The case's tasks, previewed in the Tasks button's hover card. Undefined or
   * empty falls back to the plain label card, which also covers the loading
   * and entitlement-denied cases.
   */
  tasks?: CaseTaskRead[]
  /**
   * Embedded (preview / chat artifact) density: `size-6` buttons and ring only
   * with no count text.
   */
  compact?: boolean
  /** Prepend the preview-only Properties (`0`) tab before Description (`1`). */
  showPropertiesTab?: boolean
  /** Show digit shortcut `<Kbd>` hints in hover cards. Defaults to `!compact`. */
  showShortcuts?: boolean
  /** Stack the tabs top to bottom (the route view's left rail). */
  orientation?: "horizontal" | "vertical"
  /** Extra classes for the tablist row (optical alignment at the call site). */
  className?: string
}

/**
 * The case panel switcher: a row or column of icon tabs, one per panel.
 *
 * Hand-rolled tablist rather than Radix `Tabs`: the tabpanel lives ~200 lines
 * away in `case-panel-view.tsx`, and Radix would drag the title and tags into
 * one `<Tabs>` root while activating on every arrow press.
 * Roving tabindex with manual activation — arrows move focus without
 * selecting, Enter/Space activate. Icon-only at every width by design, and no
 * overflow scroll: a horizontal row wraps onto a second line when the embedded
 * panel is narrower than its nine buttons, so no tab is ever clipped. Knows
 * nothing of routing, queries, or entitlements — the view resolves those and passes
 * results in; every panel always gets a button, and an entitlement-locked
 * press is the view's `onPanelChange` to intercept.
 */
export function CasePanelSwitcher({
  activePanel,
  onPanelChange,
  idPrefix,
  taskProgress,
  tasks,
  compact = false,
  showPropertiesTab = false,
  showShortcuts,
  orientation = "horizontal",
  className,
}: CasePanelSwitcherProps) {
  const vertical = orientation === "vertical"
  const shortcutsVisible = showShortcuts ?? !compact
  const panels: readonly CaseActivePanelDefinition[] = showPropertiesTab
    ? [CASE_PROPERTIES_PANEL, ...CASE_PANELS]
    : CASE_PANELS
  const previousKey = vertical ? "ArrowUp" : "ArrowLeft"
  const nextKey = vertical ? "ArrowDown" : "ArrowRight"
  const tablistRef = useRef<HTMLDivElement>(null)

  function handleTablistKeyDown(event: ReactKeyboardEvent<HTMLDivElement>) {
    const { key } = event
    if (
      key !== previousKey &&
      key !== nextKey &&
      key !== "Home" &&
      key !== "End"
    ) {
      return
    }
    const tabs = Array.from(
      tablistRef.current?.querySelectorAll<HTMLButtonElement>("[role='tab']") ??
        []
    )
    if (tabs.length === 0) {
      return
    }
    const currentIndex = tabs.findIndex((tab) => tab === document.activeElement)
    let nextIndex: number
    if (key === "Home") {
      nextIndex = 0
    } else if (key === "End") {
      nextIndex = tabs.length - 1
    } else if (key === previousKey) {
      nextIndex = (currentIndex - 1 + tabs.length) % tabs.length
    } else {
      nextIndex = (currentIndex + 1) % tabs.length
    }
    event.preventDefault()
    // Move focus only — manual activation. Automatic activation would fire a
    // `router.replace` per arrow press and remount the active panel.
    tabs[nextIndex]?.focus()
  }

  return (
    <div
      ref={tablistRef}
      role="tablist"
      aria-label="Case sections"
      aria-orientation={orientation}
      className={cn(
        "flex items-center",
        vertical ? "flex-col" : "flex-wrap",
        compact ? "gap-0.5" : "gap-2",
        className
      )}
      onKeyDown={handleTablistKeyDown}
    >
      {panels.map((definition) => (
        <CasePanelTabButton
          key={definition.key}
          definition={definition}
          selected={definition.key === activePanel}
          onSelect={onPanelChange}
          idPrefix={idPrefix}
          taskProgress={definition.key === "tasks" ? taskProgress : undefined}
          tasks={definition.key === "tasks" ? tasks : undefined}
          compact={compact}
          showShortcuts={shortcutsVisible}
          vertical={vertical}
        />
      ))}
    </div>
  )
}

interface CasePanelTabButtonProps {
  definition: CaseActivePanelDefinition
  selected: boolean
  onSelect: (panel: CaseActivePanelKey) => void
  idPrefix: string
  taskProgress?: CaseTaskProgress
  tasks?: CaseTaskRead[]
  compact: boolean
  showShortcuts: boolean
  vertical: boolean
}

function CasePanelTabButton({
  definition,
  selected,
  onSelect,
  idPrefix,
  taskProgress,
  tasks,
  compact,
  showShortcuts,
  vertical,
}: CasePanelTabButtonProps) {
  const Icon = definition.icon
  // Zero tasks and still-loading both render the plain icon: an empty ring
  // plus `0/0` is noise and would flash on every case open.
  const showRing = (taskProgress?.total ?? 0) > 0
  // The vertical rail is one icon wide, so the count moves to the hover card.
  const showCount = showRing && !compact && !vertical
  const hoverCardSide = vertical ? "right" : "bottom"
  // The hover card is mouse-only and never announced, so it cannot be the
  // accessible name; the count also folds in here for AT.
  const ariaLabel =
    showRing && taskProgress
      ? `${definition.label}, ${taskProgress.done} of ${taskProgress.total} done`
      : definition.label

  // Two cards behind one trigger. The Tasks tab previews its list when it has
  // one; every other tab — and Tasks itself while the query is empty, loading,
  // or entitlement-denied — keeps the label + shortcut card. Resolved in an
  // if/else rather than inline, so the JSX below stays a single expression.
  let hoverCardContent: ReactNode
  if (tasks?.length) {
    hoverCardContent = (
      // p-1 overrides the p-4 default: the rows carry their own px-2 py-1, so
      // the card's padding is just the 4px gutter around the list. Width stays
      // the default w-64 — fixed, so a long title truncates instead of
      // stretching the card to the panel's width.
      <HoverCardContent side={hoverCardSide} align="start" className="w-64 p-1">
        <CaseTaskPreviewList items={sortCaseTasksByUrgency(tasks)} />
      </HoverCardContent>
    )
  } else {
    hoverCardContent = (
      <HoverCardContent
        side={hoverCardSide}
        className="flex w-auto items-center gap-1.5 px-2 py-1"
      >
        <span className="text-xs">{definition.label}</span>
        {!showCount && showRing && taskProgress && (
          <span className="text-xs tabular-nums text-muted-foreground">
            {taskProgress.done}/{taskProgress.total}
          </span>
        )}
        {showShortcuts &&
          definition.shortcut !== undefined &&
          parseShortcutKeys({
            shortcutKeys: String(definition.shortcut),
          }).map((shortcutKey) => <Kbd key={shortcutKey}>{shortcutKey}</Kbd>)}
      </HoverCardContent>
    )
  }

  return (
    <HoverCard openDelay={350} closeDelay={100}>
      <HoverCardTrigger asChild>
        <button
          type="button"
          role="tab"
          id={casePanelTabId(idPrefix, definition.key)}
          aria-controls={casePanelPanelId(idPrefix, definition.key)}
          aria-selected={selected}
          aria-label={ariaLabel}
          tabIndex={selected ? 0 : -1}
          onClick={() => onSelect(definition.key)}
          className={cn(
            "flex shrink-0 items-center justify-center rounded-md transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
            compact ? "h-6 min-w-6" : "h-8 min-w-8",
            showCount && "gap-1 px-1.5",
            selected
              ? "bg-accent text-foreground"
              : "text-muted-foreground hover:bg-accent/60 hover:text-foreground"
          )}
        >
          {showRing && taskProgress ? (
            <CaseTaskProgressRing
              done={taskProgress.done}
              total={taskProgress.total}
              className={compact ? "size-3" : undefined}
            />
          ) : (
            <Icon className={compact ? "size-3.5" : "size-4"} />
          )}
          {showCount && taskProgress && (
            <span className="text-xs tabular-nums leading-none">
              {taskProgress.done}/{taskProgress.total}
            </span>
          )}
        </button>
      </HoverCardTrigger>
      {hoverCardContent}
    </HoverCard>
  )
}
