"use client"

import type { Editor } from "@tiptap/react"
import { formatDistanceToNow } from "date-fns"
import { useRouter, useSearchParams } from "next/navigation"
import { useCallback, useId, useMemo, useState } from "react"
import type {
  CaseDropdownDefinitionRead,
  CaseFieldReadMinimal,
  CasePriority,
  CaseRead,
  CaseSeverity,
  CaseStatus,
  CaseUpdate,
  CaseVerdict,
} from "@/client"
import { CaseClosureDialog } from "@/components/cases/case-closure-dialog"
import { CommentSection } from "@/components/cases/case-comments-section"
import {
  CaseDescriptionOutline,
  useCaseDescriptionOutline,
} from "@/components/cases/case-description-outline"
import { CaseDurationMetrics } from "@/components/cases/case-duration-metrics"
import { CASE_PANEL_GROUP_LABEL_CLASS } from "@/components/cases/case-panel-common"
import { CasePanelContent } from "@/components/cases/case-panel-content"
import { CasePanelFieldsGroup } from "@/components/cases/case-panel-fields-group"
import {
  type AssigneeInfo,
  AssigneeSelect,
  CaseDropdownSelect,
  PrioritySelect,
  SeveritySelect,
  StatusSelect,
  VerdictSelect,
} from "@/components/cases/case-panel-selectors"
import { CasePanelSummary } from "@/components/cases/case-panel-summary"
import { CasePanelSwitcher } from "@/components/cases/case-panel-switcher"
import { CasePanelTasksGroup } from "@/components/cases/case-panel-tasks-group"
import {
  CASE_PANELS,
  CASE_PROPERTIES_PANEL_KEY,
  type CaseActivePanelKey,
  casePanelPanelId,
  casePanelTabId,
  DEFAULT_CASE_PANEL,
  panelShowsComments,
  parseCaseEmbeddedPanelKey,
  parseCasePanelKey,
} from "@/components/cases/case-panels"
import { CaseParentBreadcrumb } from "@/components/cases/case-sub-cases"
import { CaseTagPicker } from "@/components/cases/case-tag-picker"
import { getCaseTaskProgress } from "@/components/cases/case-task-status"
import { CaseTriageConfidence } from "@/components/cases/case-triage-confidence"
import { CaseTriageSidebarGroup } from "@/components/cases/case-triage-sidebar-group"
import { CaseValueDrawerProvider } from "@/components/cases/case-value-drawer"
import { CaseVersionHistory } from "@/components/cases/case-version-history"
import { CaseWorkflowTrigger } from "@/components/cases/case-workflow-trigger"
import { AlertNotification } from "@/components/notifications"
import { TagBadge } from "@/components/tag-badge"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
} from "@/components/ui/sidebar"
import { Skeleton } from "@/components/ui/skeleton"
import { useCaseDurations } from "@/hooks/use-case-durations"
import { useDigitShortcuts } from "@/hooks/use-digit-shortcuts"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useIsAtLeastWidth } from "@/hooks/use-is-at-least-width"
import { useWorkspaceDetails, useWorkspaceMembers } from "@/hooks/use-workspace"
import {
  isCustomFieldValueEmpty,
  orderCustomFieldsForDisplay,
} from "@/lib/case-field-display"
import {
  useCaseDropdownDefinitions,
  useCaseDurationDefinitions,
  useCaseFields,
  useCaseTasks,
  useGetCase,
  useSetCaseDropdownValue,
  useUpdateCase,
} from "@/lib/hooks"
import { clockTimeParts } from "@/lib/time"
import { capitalizeFirst, cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

/**
 * Minimum `.tc-case-panel` width (px) at which the details rail stays docked:
 * the 384px (24rem) rail plus a ~656px minimum usable case body. Held at 1040
 * rather than tracking the rail width down, so a narrowing row stacks slightly
 * earlier and hands the body its full width instead of squeezing the tabs.
 */
const CASE_DETAILS_DOCK_MIN_WIDTH = 1040

/**
 * Minimum `.tc-case-panel` width (px) for the description outline column: the
 * docked layout at {@link CASE_DETAILS_DOCK_MIN_WIDTH} plus the 224px outline,
 * plus a little slack so the body is never squeezed below its docked minimum.
 */
const CASE_OUTLINE_MIN_WIDTH = 1320

/** Width of the docked details rail. */
const CASE_DETAILS_RAIL_WIDTH_CLASS = "w-[24rem]"

interface CasePanelViewProps {
  caseId: string
  embedded?: boolean
  /** Bind digit tab shortcuts (`0`–`9` when embedded, `1`–`9` on routes). Defaults to `!embedded`. */
  enableShortcuts?: boolean
  /** Show version history in this panel's switcher bar instead of a route header. */
  showPanelVersionHistory?: boolean
  initialTab?: string | null
  onTabChange?: (tab: string) => void
}

/** Required-on-closure fields the case has. */
function requiredClosureFields(
  definitions: CaseFieldReadMinimal[] | undefined,
  caseData: CaseRead
): CaseFieldReadMinimal[] {
  const caseFieldIds = new Set(caseData.fields.map((field) => field.id))
  return (definitions ?? []).filter(
    (field) =>
      !field.reserved && field.required_on_closure && caseFieldIds.has(field.id)
  )
}

/** Full case details view: panel tabs, title, tags, active panel, and the properties rail. */
export function CasePanelView({
  caseId,
  embedded = false,
  enableShortcuts,
  showPanelVersionHistory = false,
  initialTab,
  onTabChange,
}: CasePanelViewProps) {
  const workspaceId = useWorkspaceId()
  const { members } = useWorkspaceMembers(workspaceId)
  const { workspace } = useWorkspaceDetails()
  const router = useRouter()
  const searchParams = useSearchParams()
  const { hasEntitlement } = useEntitlements()
  const caseAddonsEnabled = hasEntitlement("case_addons")
  const requiredProperties =
    workspace?.settings?.case_closure_required_properties ?? []

  const {
    caseData,
    caseDataIsLoading,
    caseDataIsFetching,
    caseDataUpdatedAt,
    caseDataError,
  } = useGetCase({
    caseId,
    workspaceId,
  })
  // Durations follow the case: GET /cases/{id} records a case_viewed event,
  // and a duration can start or end on it. Each completed case fetch starts a
  // new durations read (keyed by its time), and none runs while the case is
  // fetching. Every change that invalidates the case (see
  // invalidateCaseActivityQueries) therefore refreshes durations too.
  const { caseDurations, caseDurationsIsLoading } = useCaseDurations({
    caseId,
    workspaceId,
    caseVersion: caseDataUpdatedAt,
    enabled: caseAddonsEnabled && Boolean(caseData) && !caseDataIsFetching,
  })
  const { caseDurationDefinitions, caseDurationDefinitionsIsLoading } =
    useCaseDurationDefinitions(workspaceId, caseAddonsEnabled)
  const { updateCase } = useUpdateCase({
    workspaceId,
    caseId,
  })
  const { dropdownDefinitions } = useCaseDropdownDefinitions(
    workspaceId,
    caseAddonsEnabled
  )
  const setDropdownValue = useSetCaseDropdownValue(workspaceId)
  const { caseFields: caseFieldDefinitions } = useCaseFields(workspaceId)
  const [closureDialog, setClosureDialog] = useState<{
    open: boolean
    targetStatus: "closed" | "resolved"
  } | null>(null)
  const customFields = useMemo(
    () => (caseData?.fields ?? []).filter((field) => !field.reserved),
    [caseData?.fields]
  )
  const [showAllCustomFields, setShowAllCustomFields] = useState(false)
  const showPropertiesTab = embedded
  const shortcutsEnabled = enableShortcuts ?? !embedded
  const [embeddedPanel, setEmbeddedPanel] = useState<CaseActivePanelKey>(
    () => parseCaseEmbeddedPanelKey(initialTab) ?? DEFAULT_CASE_PANEL
  )
  const visibleCustomFields = useMemo(
    () => orderCustomFieldsForDisplay(customFields, showAllCustomFields),
    [customFields, showAllCustomFields]
  )
  // Active panel from the URL `?tab=` param (or embedded state), defaulting
  // to the description.
  const routePanel =
    parseCasePanelKey(searchParams?.get("tab")) ?? DEFAULT_CASE_PANEL
  const activePanel: CaseActivePanelKey = embedded ? embeddedPanel : routePanel
  const panelIdPrefix = useId()

  // The ring's query lives in the view, not the Tasks panel: the switcher
  // must show progress while the panel is unmounted. React Query dedupes on
  // the shared ["case-tasks", ...] key, so mounting the panel adds no second
  // request and its mutations refresh the ring for free.
  const { caseTasks, caseTasksIsLoading } = useCaseTasks({
    caseId,
    workspaceId,
  })
  const taskProgress = useMemo(
    () => getCaseTaskProgress(caseTasks),
    [caseTasks]
  )

  // Measure the container, not the viewport: the chat sidebar
  // (`ResizableSidebar`, 450px default) is a sibling flex child, so with chat
  // open the case row is far narrower than the window and a viewport media
  // query would wrongly keep the rail docked.
  // A callback ref, not `useRef`: the measured node renders below the loading
  // and error early returns, so a ref object would still be null on the first
  // effect run and the observer would never attach.
  const [rootNode, setRootNode] = useState<HTMLDivElement | null>(null)
  const canDock = useIsAtLeastWidth(rootNode, CASE_DETAILS_DOCK_MIN_WIDTH)
  const canShowOutline = useIsAtLeastWidth(rootNode, CASE_OUTLINE_MIN_WIDTH)
  // A state setter, so the editor's ready effect sees a stable callback.
  const [descriptionEditor, setDescriptionEditor] = useState<Editor | null>(
    null
  )
  const descriptionOutline = useCaseDescriptionOutline(
    embedded ? null : descriptionEditor
  )
  const isPropertiesPanel = activePanel === CASE_PROPERTIES_PANEL_KEY
  const isSessionsPanel = activePanel === "agent-sessions"
  const showInlineComments =
    !isPropertiesPanel &&
    activePanel !== "comments" &&
    panelShowsComments(activePanel, workspace?.settings?.case_comment_tabs)
  const showDockedDetails = !embedded && canDock && !isSessionsPanel
  const showInlineDetails = !embedded && !canDock
  const showOutline =
    !embedded &&
    canShowOutline &&
    activePanel === "description" &&
    descriptionOutline.length > 0

  // Re-sync the embedded panel only when the case or `initialTab` changes, so
  // a tab press in a host without `initialTab` (the side panel) sticks.
  const [embeddedPanelSource, setEmbeddedPanelSource] = useState({
    caseId,
    initialTab,
  })
  if (
    embeddedPanelSource.caseId !== caseId ||
    embeddedPanelSource.initialTab !== initialTab
  ) {
    setEmbeddedPanelSource({ caseId, initialTab })
    setEmbeddedPanel(
      parseCaseEmbeddedPanelKey(initialTab) ?? DEFAULT_CASE_PANEL
    )
  }

  const handlePanelChange = useCallback(
    (panel: CaseActivePanelKey) => {
      if (embedded) {
        setEmbeddedPanel(panel)
        onTabChange?.(panel)
        return
      }
      if (panel === CASE_PROPERTIES_PANEL_KEY) {
        return
      }
      // `replace`, not `push`, so Back leaves the page instead of walking
      // panel history; `scroll: false` keeps the body's scroll position.
      // Preserve the other query params rather than dropping them.
      const params = new URLSearchParams(searchParams?.toString() ?? "")
      params.set("tab", panel)
      router.replace(
        `/workspaces/${workspaceId}/cases/${caseId}?${params.toString()}`,
        { scroll: false }
      )
    },
    [embedded, router, searchParams, workspaceId, caseId, onTabChange]
  )

  const handleDigitShortcut = useCallback(
    (digit: number) => {
      if (digit === 0 && showPropertiesTab) {
        handlePanelChange(CASE_PROPERTIES_PANEL_KEY)
        return
      }
      const definition = CASE_PANELS.find((panel) => panel.shortcut === digit)
      if (!definition) {
        return
      }
      // Digits never renumber, and a locked panel's digit behaves exactly
      // like pressing its tab — `handlePanelChange` opens the dialog.
      handlePanelChange(definition.key)
    },
    [handlePanelChange, showPropertiesTab]
  )

  // Enabled on the case route by default and opted-in by the cases overview
  // side panel (`CaseSidePanel`). Chat artifacts keep it off so a case route
  // and a chat artifact mounted together never switch both on one keypress.
  useDigitShortcuts({
    count: CASE_PANELS.filter((panel) => panel.shortcut !== undefined).length,
    includeZero: showPropertiesTab,
    onDigit: handleDigitShortcut,
    enabled: shortcutsEnabled,
    hostElement: rootNode,
  })

  if (caseDataIsLoading) {
    return (
      <div className="flex h-full flex-col space-y-4 p-4">
        <div className="flex items-center justify-between border-b p-4">
          <div className="flex items-center space-x-4">
            <Skeleton className="h-4 w-16" />
            <div className="flex items-center space-x-2">
              <Skeleton className="h-3 w-32" />
              <Skeleton className="h-3 w-32" />
            </div>
          </div>
        </div>
        <Skeleton className="h-6 w-full" />
        <Skeleton className="h-[200px] w-full" />
        <div className="flex space-x-4">
          <Skeleton className="h-6 w-20" />
          <Skeleton className="h-6 w-20" />
          <Skeleton className="h-6 w-20" />
        </div>
      </div>
    )
  }
  if (caseDataError || !caseData) {
    return (
      <AlertNotification
        level="error"
        message={caseDataError?.message ?? "Error occurred loading case data"}
      />
    )
  }

  const handleStatusChange = async (newStatus: CaseStatus) => {
    if (newStatus === caseData.status) return
    if (
      caseAddonsEnabled &&
      (newStatus === "closed" || newStatus === "resolved")
    ) {
      const reqFields = requiredClosureFields(caseFieldDefinitions, caseData)
      const reqDropdowns =
        dropdownDefinitions?.filter((d) => d.required_on_closure) ?? []

      const hasEmptyVerdict =
        requiredProperties.includes("verdict") && caseData.verdict == null
      const hasEmptyField = reqFields.some((f) => {
        const field = caseData.fields.find((cf) => cf.id === f.id)
        return isCustomFieldValueEmpty(field?.value)
      })
      const hasEmptyDropdown = reqDropdowns.some((d) => {
        const dv = caseData.dropdown_values.find(
          (v) => v.definition_id === d.id
        )
        return !dv?.option_id
      })

      if (hasEmptyVerdict || hasEmptyField || hasEmptyDropdown) {
        setClosureDialog({ open: true, targetStatus: newStatus })
        return
      }
    }
    await updateCase({ status: newStatus })
  }

  const handlePriorityChange = async (newPriority: CasePriority) => {
    const params = {
      priority: newPriority,
    }
    await updateCase(params)
  }

  const handleSeverityChange = async (newSeverity: CaseSeverity) => {
    const params = {
      severity: newSeverity,
    }
    await updateCase(params)
  }

  const handleVerdictChange = async (newVerdict: CaseVerdict | null) => {
    await updateCase({ verdict: newVerdict })
  }

  const handleAssigneeChange = async (newAssignee?: AssigneeInfo | null) => {
    const params: Partial<CaseUpdate> = {
      assignee_id: newAssignee?.id || null,
    }
    await updateCase(params)
  }

  const panelFieldRowClassName = cn(
    "group -mx-2 flex h-7 w-full min-w-0 max-w-full cursor-pointer items-center gap-2 rounded-sm px-2 transition-colors hover:bg-muted/70 focus-within:bg-muted/70",
    embedded
      ? "[@container(max-width:360px)]:h-auto [@container(max-width:360px)]:min-h-12 [@container(max-width:360px)]:flex-col [@container(max-width:360px)]:items-stretch [@container(max-width:360px)]:gap-0.5 [@container(max-width:360px)]:py-1"
      : undefined
  )
  // `a[data-case-field-link]` covers the URL field, whose value renders as a
  // real anchor so cmd-click opens a new tab. Plain anchors are deliberately
  // excluded: clicking blank row space must never navigate away.
  const panelFieldRowInteractiveSelector =
    "input:not([type='hidden']):not([disabled]), textarea:not([disabled]), [role='combobox']:not([aria-disabled='true']), button:not([disabled]), a[data-case-field-link]"
  const panelFieldRowTargetSelector =
    "button:not([disabled]), input:not([type='hidden']):not([disabled]), textarea:not([disabled]), [role='combobox']:not([aria-disabled='true']), a[href]"
  const handlePanelFieldRowClick = (
    event: React.MouseEvent<HTMLDivElement>
  ) => {
    const target = event.target as HTMLElement | null
    // The value drawer portals out of the row but its clicks still bubble
    // here through React: only clicks inside the row's own DOM count.
    if (!target || !event.currentTarget.contains(target)) {
      return
    }
    if (target.closest(panelFieldRowTargetSelector)) {
      return
    }

    const controlContainer = event.currentTarget.querySelector<HTMLElement>(
      ".tc-case-panel-row-control"
    )
    const control = controlContainer?.querySelector<HTMLElement>(
      panelFieldRowInteractiveSelector
    )
    if (!control) return

    if (
      control instanceof HTMLInputElement ||
      control instanceof HTMLTextAreaElement
    ) {
      control.focus()
      return
    }

    control.click()
    control.focus()
  }

  const panelSelectTriggerClassName = cn(
    "h-7 w-full min-w-0 max-w-full justify-end border-none px-2 text-right text-sm hover:bg-transparent focus:ring-0 focus-visible:ring-0 focus-visible:ring-offset-0 data-[state=open]:border-none data-[state=open]:ring-0 [&>span]:min-w-0 [&>span]:w-full",
    embedded
      ? "[@container(max-width:360px)]:justify-start [@container(max-width:360px)]:px-0 [@container(max-width:360px)]:text-left"
      : undefined
  )
  const panelControlClassName = cn(
    "tc-case-panel-row-control ml-auto min-w-0 max-w-full flex-1",
    embedded
      ? "[@container(max-width:360px)]:ml-0 [@container(max-width:360px)]:w-full [@container(max-width:360px)]:flex-none"
      : undefined
  )
  const panelLabelClassName = cn(
    "min-w-0 truncate text-sm text-muted-foreground",
    embedded && "[@container(max-width:360px)]:w-full"
  )
  // Stacked details push a tab far down the page. The hypotheses view reads
  // against the triage result, so there only the one-line Triage summary stays
  // above the tab and the remaining details follow it.
  const leadWithTriage = showInlineDetails && activePanel === "hypotheses"
  const triageGroup = (
    <CaseTriageSidebarGroup
      caseId={caseId}
      workspaceId={workspaceId}
      compact={showInlineDetails}
    />
  )
  const caseDetailsContent = (
    <>
      <SidebarGroup className="mb-4 pb-0">
        <SidebarGroupLabel className={CASE_PANEL_GROUP_LABEL_CLASS}>
          Timestamps
        </SidebarGroupLabel>
        <SidebarGroupContent className="px-2">
          <div className="flex flex-col gap-1">
            {(
              [
                ["Created", caseData.created_at],
                ["Updated", caseData.updated_at],
              ] as const
            ).map(([label, timestamp]) => (
              <CaseTimestampRow
                hoverSide={canDock ? "left" : "bottom"}
                key={label}
                label={label}
                value={timestamp}
                labelClassName={panelLabelClassName}
              />
            ))}
          </div>
        </SidebarGroupContent>
      </SidebarGroup>
      {caseAddonsEnabled && (
        // mb-4 opens the same section gap above Properties that Fields
        // opens below it.
        <CaseDurationMetrics
          durations={caseDurations}
          definitions={caseDurationDefinitions}
          isLoading={caseDurationsIsLoading || caseDurationDefinitionsIsLoading}
          className="mb-4"
        />
      )}
      {!leadWithTriage && triageGroup}
      <SidebarGroup>
        <SidebarGroupLabel className={CASE_PANEL_GROUP_LABEL_CLASS}>
          Properties
        </SidebarGroupLabel>
        <SidebarGroupContent className="px-2">
          {/* gap-1, not gap-2: grouping is read from the ratio of
              between-section to within-section whitespace. A 4px row gap
              against the ~32px section gap gives ~8:1, so the sections
              separate clearly without spending more vertical space. Keep in
              sync with `case-panel-fields-group.tsx`. */}
          <div className="flex flex-col gap-1">
            <div
              className={panelFieldRowClassName}
              onClick={handlePanelFieldRowClick}
            >
              <span className={panelLabelClassName}>Status</span>
              <div className={panelControlClassName}>
                <StatusSelect
                  status={caseData.status}
                  onValueChange={handleStatusChange}
                  showLabel={false}
                  triggerClassName={panelSelectTriggerClassName}
                  valueClassName="text-sm"
                />
              </div>
            </div>
            <div
              className={panelFieldRowClassName}
              onClick={handlePanelFieldRowClick}
            >
              <span className={panelLabelClassName}>Priority</span>
              <div className={panelControlClassName}>
                <PrioritySelect
                  priority={caseData.priority || "unknown"}
                  onValueChange={handlePriorityChange}
                  showLabel={false}
                  triggerClassName={panelSelectTriggerClassName}
                  valueClassName="text-sm"
                />
              </div>
            </div>
            <div
              className={panelFieldRowClassName}
              onClick={handlePanelFieldRowClick}
            >
              <span className={panelLabelClassName}>Severity</span>
              <div className={panelControlClassName}>
                <SeveritySelect
                  severity={caseData.severity || "unknown"}
                  onValueChange={handleSeverityChange}
                  showLabel={false}
                  triggerClassName={panelSelectTriggerClassName}
                  valueClassName="text-sm"
                />
              </div>
            </div>
            <div
              className={panelFieldRowClassName}
              onClick={handlePanelFieldRowClick}
            >
              <span className={panelLabelClassName}>Verdict</span>
              <div
                className={cn(
                  panelControlClassName,
                  "flex items-center justify-end gap-2"
                )}
              >
                <CaseTriageConfidence
                  caseId={caseId}
                  workspaceId={workspaceId}
                  verdict={caseData.verdict}
                />
                <VerdictSelect
                  verdict={caseData.verdict}
                  onValueChange={handleVerdictChange}
                  showLabel={false}
                  triggerClassName={panelSelectTriggerClassName}
                  valueClassName="text-sm"
                />
              </div>
            </div>
            <div
              className={panelFieldRowClassName}
              onClick={handlePanelFieldRowClick}
            >
              <span className={panelLabelClassName}>Assignee</span>
              <div className={panelControlClassName}>
                <AssigneeSelect
                  assignee={caseData.assignee}
                  workspaceMembers={members ?? []}
                  onValueChange={handleAssigneeChange}
                  showLabel={false}
                  triggerClassName={panelSelectTriggerClassName}
                  valueClassName="text-sm"
                />
              </div>
            </div>
            {caseAddonsEnabled &&
              dropdownDefinitions?.map((def: CaseDropdownDefinitionRead) => {
                const currentValue = caseData.dropdown_values?.find(
                  (dv) => dv.definition_id === def.id
                )
                return (
                  <div
                    key={def.id}
                    className={panelFieldRowClassName}
                    onClick={handlePanelFieldRowClick}
                  >
                    <span className={panelLabelClassName} title={def.name}>
                      {def.name}
                    </span>
                    <div className={panelControlClassName}>
                      <CaseDropdownSelect
                        definition={def}
                        currentValue={currentValue}
                        onValueChange={(optionId) =>
                          setDropdownValue.mutate({
                            caseId: caseData.id,
                            definitionId: def.id,
                            optionId,
                          })
                        }
                        showLabel={false}
                        triggerClassName={panelSelectTriggerClassName}
                        valueClassName="text-sm"
                      />
                    </div>
                  </div>
                )
              })}
          </div>
        </SidebarGroupContent>
      </SidebarGroup>
      {activePanel !== "tasks" && (
        <CasePanelTasksGroup
          caseId={caseId}
          workspaceId={workspaceId}
          caseData={caseData}
          tasks={caseTasks}
          isLoading={caseTasksIsLoading}
          taskProgress={taskProgress}
          onOpenTasksTab={() => handlePanelChange("tasks")}
        />
      )}
      <CasePanelFieldsGroup
        customFields={customFields}
        visibleCustomFields={visibleCustomFields}
        showAll={showAllCustomFields}
        onToggleShowAll={() => setShowAllCustomFields((prev) => !prev)}
        updateCase={updateCase}
        rowClassName={panelFieldRowClassName}
        labelClassName={panelLabelClassName}
        controlClassName={panelControlClassName}
        inputClassName={cn(
          "w-full min-w-0 max-w-full border-none text-sm hover:bg-transparent focus:ring-0 focus-visible:ring-0 focus-visible:ring-offset-0",
          embedded &&
            "[@container(max-width:360px)]:px-0 [@container(max-width:360px)]:text-left"
        )}
        onRowClick={handlePanelFieldRowClick}
        hoverSide={canDock ? "left" : "bottom"}
      />
    </>
  )

  // The hypotheses tab lays out a list beside the evidence, so on the full
  // page it takes the whole width left of the details rail.
  const isWidePanel = activePanel === "hypotheses" && !embedded
  const columnClassName = cn(
    "mx-auto w-full min-w-0",
    isWidePanel ? "max-w-none" : "max-w-4xl",
    embedded
      ? "px-4 pt-3 [@container(max-width:280px)]:px-3 [@container(max-width:360px)]:px-3.5"
      : "px-4 pt-8 lg:px-6"
  )

  // Title and tags, plus the panel tabs when embedded.
  const caseHeader = (
    <div className="flex flex-col">
      {caseData.parent && (
        <CaseParentBreadcrumb
          parent={caseData.parent}
          workspaceId={workspaceId}
        />
      )}
      <div className="flex items-start gap-2 py-1.5 first:pt-0 last:pb-0">
        <div className="min-w-0 flex-1">
          <CasePanelSummary
            caseData={caseData}
            updateCase={updateCase}
            compact={embedded}
          />
        </div>
      </div>
      <div className="flex items-start justify-between gap-3 py-1.5 first:pt-0 last:pb-0">
        <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-2.5">
          {caseData.tags?.length ? (
            caseData.tags.map((tag) => <TagBadge key={tag.id} tag={tag} />)
          ) : (
            <span className="text-xs text-muted-foreground">No tags</span>
          )}
        </div>
        <CaseTagPicker
          caseId={caseId}
          workspaceId={workspaceId}
          appliedTags={caseData.tags}
        />
      </div>
      {/* The embedded panel has no room for a side rail, so its tabs stay in
          a row under the tags. */}
      {embedded && (
        <div className="flex items-center justify-between gap-2 pt-3">
          <CasePanelSwitcher
            activePanel={activePanel}
            onPanelChange={handlePanelChange}
            idPrefix={panelIdPrefix}
            taskProgress={taskProgress}
            tasks={caseTasks}
            compact
            showPropertiesTab={showPropertiesTab}
            showShortcuts={shortcutsEnabled}
          />
          <CaseVersionHistory
            workspaceId={workspaceId}
            caseId={caseId}
            caseLabel={caseData.short_id}
          />
        </div>
      )}
    </div>
  )

  return (
    <CaseValueDrawerProvider>
      <CaseWorkflowTrigger caseData={caseData} />
      {/* The case sits on the plain page background, the same surface the nav
          rail and every other route paint. The boxes inside it — tasks,
          comments, duration pills — are the tinted ones, so contrast comes
          from the content rather than from a wash under the whole panel. */}
      <div
        ref={setRootNode}
        className={cn(
          "tc-case-panel flex h-full w-full min-w-0 flex-col",
          embedded && "@container"
        )}
      >
        <div className="flex min-h-0 flex-1">
          {/* The route view's tabs: a rail down the left edge. A 10px inset
              before the 32px tabs puts their icons on the same axis as the
              sidebar toggle in the page header (px-3 + a 28px button), and
              the rail ends 2px past them. */}
          {!embedded && (
            <div className="flex w-11 shrink-0 flex-col items-start gap-2 pl-2.5 pt-3">
              <CasePanelSwitcher
                activePanel={activePanel}
                onPanelChange={handlePanelChange}
                idPrefix={panelIdPrefix}
                taskProgress={taskProgress}
                tasks={caseTasks}
                orientation="vertical"
              />
              {showPanelVersionHistory ? (
                <CaseVersionHistory
                  workspaceId={workspaceId}
                  caseId={caseId}
                  caseLabel={caseData.short_id}
                />
              ) : null}
            </div>
          )}
          {showOutline && (
            <CaseDescriptionOutline
              editor={descriptionEditor}
              items={descriptionOutline}
              className="w-56 shrink-0"
            />
          )}
          {/* One tree for every panel: Agent sessions hides the body below
              the header instead of swapping layouts, so the tab keeps focus. */}
          <div className="flex min-h-0 min-w-0 flex-1 flex-col">
            {/* The viewport override neutralizes Radix's `display: table`
                sizing div, whose intrinsic sizing lets any nowrap text (a
                truncating task title, say) inflate the whole body column past
                the viewport instead of truncating. Applied in both modes: the
                body is designed to wrap or truncate, never to scroll
                horizontally. */}
            <ScrollArea
              hideScrollbar
              className={cn(
                "min-w-0 [&_[data-radix-scroll-area-viewport]>div]:!block [&_[data-radix-scroll-area-viewport]>div]:!w-full [&_[data-radix-scroll-area-viewport]>div]:!min-w-0 [&_[data-radix-scroll-area-viewport]>div]:!max-w-full",
                isSessionsPanel ? "shrink-0" : "min-h-0 flex-1",
                // The route view shows the case title in the page header, so
                // Agent sessions gets the full height there.
                isSessionsPanel && !embedded && "hidden"
              )}
            >
              <div
                className={cn(
                  columnClassName,
                  isSessionsPanel ? "pb-3" : embedded ? "pb-12" : "pb-16"
                )}
              >
                {caseHeader}

                {/* When the full-page route is too narrow to dock the rail,
                  stack the details between the tags and the description so the
                  primary metadata stays reachable rather than sitting below
                  the editor. Embedded/preview views put these details in their
                  own Properties (`0`) tab instead. */}
                {showInlineDetails && !isSessionsPanel && (
                  <div className="mb-4 border-b pt-12 pb-2 [&_[data-sidebar=group-content]]:px-0 [&_[data-sidebar=group-label]]:px-0 [&_[data-sidebar=group]]:px-0">
                    {leadWithTriage ? triageGroup : caseDetailsContent}
                  </div>
                )}

                {/* Exactly one panel at a time; inactive panels unmount. The
                  description supplies its own top whitespace: a 60px sticky
                  toolbar band that is `visibility: hidden` at rest (see
                  cases/editor.css), which lands its first line of text ~68px
                  below the tags. `mt-16` starts every other panel on that same
                  y, so switching tabs does not walk the content up and down
                  the column. */}
                {!isSessionsPanel && (
                  <div
                    role="tabpanel"
                    id={casePanelPanelId(panelIdPrefix, activePanel)}
                    aria-labelledby={casePanelTabId(panelIdPrefix, activePanel)}
                    className={cn(
                      !isPropertiesPanel &&
                        activePanel !== "description" &&
                        "mt-16",
                      isPropertiesPanel &&
                        "mt-6 [&_[data-sidebar=group-content]]:px-0 [&_[data-sidebar=group-label]]:px-0 [&_[data-sidebar=group]]:px-0"
                    )}
                  >
                    {isPropertiesPanel ? (
                      caseDetailsContent
                    ) : (
                      <>
                        <CasePanelContent
                          panel={activePanel}
                          caseId={caseId}
                          workspaceId={workspaceId}
                          caseData={caseData}
                          updateCase={updateCase}
                          embedded={embedded}
                          onDescriptionEditorReady={
                            embedded ? undefined : setDescriptionEditor
                          }
                        />
                        {leadWithTriage && (
                          <div className="mt-12 border-t pt-8 [&_[data-sidebar=group-content]]:px-0 [&_[data-sidebar=group-label]]:px-0 [&_[data-sidebar=group]]:px-0">
                            {caseDetailsContent}
                          </div>
                        )}
                        {showInlineComments && (
                          <section
                            aria-label="Comments"
                            className="mt-12 space-y-4 border-t pt-8"
                          >
                            <h3 className="text-sm font-medium text-muted-foreground">
                              Comments
                            </h3>
                            <CommentSection
                              key={caseId}
                              caseId={caseId}
                              workspaceId={workspaceId}
                            />
                          </section>
                        )}
                      </>
                    )}
                  </div>
                )}
              </div>
            </ScrollArea>
            {/* Agent sessions takes the whole panel below the header: no
                  properties, and the transcript owns its scroll. */}
            {isSessionsPanel && (
              <div
                role="tabpanel"
                id={casePanelPanelId(panelIdPrefix, activePanel)}
                aria-labelledby={casePanelTabId(panelIdPrefix, activePanel)}
                className={cn("min-h-0 flex-1", embedded && "border-t")}
              >
                <CasePanelContent
                  panel={activePanel}
                  caseId={caseId}
                  workspaceId={workspaceId}
                  caseData={caseData}
                  updateCase={updateCase}
                  embedded={embedded}
                />
              </div>
            )}
          </div>
          {showDockedDetails && (
            <Sidebar
              side="right"
              collapsible="none"
              className={cn(
                "shrink-0 bg-transparent text-foreground",
                CASE_DETAILS_RAIL_WIDTH_CLASS
              )}
            >
              <SidebarContent className="h-full">
                {/* pt-5 lands the "Properties" label text level with the
                    case title text. */}
                <div className="px-2 pt-5">{caseDetailsContent}</div>
              </SidebarContent>
            </Sidebar>
          )}
        </div>
      </div>
      {closureDialog && (
        <CaseClosureDialog
          open={closureDialog.open}
          onOpenChange={(open) => {
            if (!open) setClosureDialog(null)
          }}
          targetStatus={closureDialog.targetStatus}
          requiredProperties={requiredProperties}
          requiredFields={requiredClosureFields(caseFieldDefinitions, caseData)}
          requiredDropdowns={
            dropdownDefinitions?.filter((d) => d.required_on_closure) ?? []
          }
          currentFieldValues={Object.fromEntries(
            caseData.fields
              .filter((f) => !f.reserved)
              .map((f) => [f.id, f.value])
          )}
          currentDropdownValues={caseData.dropdown_values}
          currentVerdict={caseData.verdict}
          onSubmit={async (data) => {
            await updateCase({
              ...data,
              status: closureDialog.targetStatus,
            })
          }}
        />
      )}
    </CaseValueDrawerProvider>
  )
}

/** A timestamp row in UTC; hovering shows how long ago it was and local time. */
function CaseTimestampRow({
  label,
  value,
  labelClassName,
  hoverSide,
}: {
  label: string
  value: string
  labelClassName: string
  hoverSide: "left" | "bottom"
}) {
  const date = new Date(value)
  const utc = clockTimeParts(date, "UTC")
  const local = clockTimeParts(date)
  return (
    <HoverCard openDelay={150} closeDelay={50}>
      <HoverCardTrigger asChild>
        <div className="-mx-2 flex h-7 w-full min-w-0 max-w-full cursor-default items-center gap-2 rounded-sm px-2 transition-colors hover:bg-muted/70">
          <span className={cn(labelClassName, "shrink-0")}>{label}</span>
          <span className="ml-auto flex min-w-0 items-baseline gap-1.5 whitespace-nowrap pr-2 text-sm tabular-nums">
            <span className="truncate">{utc.date}</span>
            <span>{utc.time}</span>
            <span className="text-xs text-muted-foreground">{utc.zone}</span>
          </span>
        </div>
      </HoverCardTrigger>
      <HoverCardContent
        side={hoverSide}
        align={hoverSide === "left" ? "center" : "end"}
        sideOffset={hoverSide === "left" ? 12 : 4}
        collisionPadding={8}
        className="w-auto min-w-56 p-3 text-xs"
      >
        <p className="font-medium text-foreground">
          {capitalizeFirst(formatDistanceToNow(date, { addSuffix: true }))}
        </p>
        <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 tabular-nums">
          <dt className="text-muted-foreground">Local</dt>
          <dd className="text-right">
            {local.date}, {local.time}{" "}
            <span className="text-muted-foreground">{local.zone}</span>
          </dd>
          <dt className="text-muted-foreground">UTC</dt>
          <dd className="text-right">
            {utc.date}, {utc.time}
          </dd>
        </dl>
      </HoverCardContent>
    </HoverCard>
  )
}
