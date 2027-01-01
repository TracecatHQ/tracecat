"use client"

import type { Editor } from "@tiptap/react"
import type { CaseRead, CaseUpdate } from "@/client"
import { CaseAgentSessionsPanel } from "@/components/cases/case-agent-sessions-panel"
import { CaseAttachmentsSection } from "@/components/cases/case-attachments-section"
import { CommentSection } from "@/components/cases/case-comments-section"
import { CaseHypothesesPanel } from "@/components/cases/case-hypotheses-panel"
import { CaseLinkedRowsSection } from "@/components/cases/case-linked-rows-section"
import { CasePanelDescription } from "@/components/cases/case-panel-description"
import type { CasePanelKey } from "@/components/cases/case-panels"
import { CasePayloadSection } from "@/components/cases/case-payload-section"
import { CaseSubCasesPanel } from "@/components/cases/case-sub-cases"
import { CaseTasksPanel } from "@/components/cases/case-tasks-panel"
import { CaseFeed } from "@/components/cases/cases-feed"

/** Props for {@link CasePanelContent}. */
export interface CasePanelContentProps {
  /** Panel to render. The view resolves entitlement-hidden keys first. */
  panel: CasePanelKey
  caseId: string
  workspaceId: string
  caseData: CaseRead
  updateCase: (caseData: CaseUpdate) => Promise<unknown>
  /** Embedded (chat artifact) density, forwarded to panels that support it. */
  embedded?: boolean
  /** Receives the description editor instance (or `null` when it unmounts). */
  onDescriptionEditorReady?: (editor: Editor | null) => void
}

/**
 * Maps the active switcher key to its panel section. Extracted from
 * `case-panel-view.tsx` so the view stays focused on layout and state.
 * Inactive panels are unmounted, not hidden — see the mounting resolution in
 * the case details redesign plan.
 */
export function CasePanelContent({
  panel,
  caseId,
  workspaceId,
  caseData,
  updateCase,
  embedded = false,
  onDescriptionEditorReady,
}: CasePanelContentProps) {
  switch (panel) {
    case "description":
      return (
        <CasePanelDescription
          caseData={caseData}
          updateCase={updateCase}
          compact={embedded}
          onEditorReady={onDescriptionEditorReady}
        />
      )
    case "comments":
      return (
        <CommentSection
          key={caseId}
          caseId={caseId}
          workspaceId={workspaceId}
        />
      )
    case "tasks":
      return (
        <CaseTasksPanel
          caseId={caseId}
          workspaceId={workspaceId}
          caseData={caseData}
        />
      )
    case "attachments":
      return (
        <CaseAttachmentsSection caseId={caseId} workspaceId={workspaceId} />
      )
    case "rows":
      return <CaseLinkedRowsSection caseId={caseId} workspaceId={workspaceId} />
    case "payload":
      return <CasePayloadSection caseData={caseData} />
    case "activity":
      return (
        <CaseFeed
          caseId={caseId}
          workspaceId={workspaceId}
          caseFields={caseData.fields}
        />
      )
    case "hypotheses":
      return (
        <CaseHypothesesPanel
          caseId={caseId}
          workspaceId={workspaceId}
          verdict={caseData.verdict}
          onVerdictChange={(verdict) => updateCase({ verdict })}
        />
      )
    case "agent-sessions":
      return (
        <CaseAgentSessionsPanel
          caseId={caseId}
          workspaceId={workspaceId}
          embedded={embedded}
        />
      )
    case "sub-cases":
      return <CaseSubCasesPanel caseData={caseData} workspaceId={workspaceId} />
  }
}
