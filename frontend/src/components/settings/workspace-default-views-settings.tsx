"use client"

import type {
  AgentSessionViewRead,
  WorkflowRunViewRead,
  WorkspaceRead,
  WorkspaceSettingsUpdate,
} from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useCaseViews } from "@/hooks/use-case-views"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useSavedViews } from "@/hooks/use-saved-views"
import { useWorkspaceSettings } from "@/lib/hooks"

const ALL_VALUE = "__all__"

interface ViewOption {
  id: string
  name: string
}

interface WorkspaceDefaultViewsSettingsProps {
  workspace: WorkspaceRead
}

function DefaultViewSelect({
  id,
  value,
  allLabel,
  builtins,
  shared,
  disabled,
  onChange,
}: {
  id: string
  value: string | null
  allLabel: string
  builtins: ViewOption[]
  shared: ViewOption[]
  disabled: boolean
  onChange: (nextViewId: string | null) => void
}) {
  const knownIds = new Set([
    ...builtins.map((view) => view.id),
    ...shared.map((view) => view.id),
  ])
  const hasUnknownValue = Boolean(value && !knownIds.has(value))
  const selectedValue = value ?? ALL_VALUE

  return (
    <Select
      value={selectedValue}
      disabled={disabled}
      onValueChange={(nextValue) => {
        const nextId = nextValue === ALL_VALUE ? null : nextValue
        if (nextId !== value) {
          onChange(nextId)
        }
      }}
    >
      <SelectTrigger id={id} className="w-52">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL_VALUE}>{allLabel}</SelectItem>
        {hasUnknownValue && value && (
          <SelectItem value={value}>Unavailable view</SelectItem>
        )}
        {builtins.length > 0 && (
          <SelectGroup>
            <SelectLabel>Built-in</SelectLabel>
            {builtins.map((view) => (
              <SelectItem key={view.id} value={view.id}>
                {view.name}
              </SelectItem>
            ))}
          </SelectGroup>
        )}
        {shared.length > 0 && (
          <SelectGroup>
            <SelectLabel>Workspace views</SelectLabel>
            {shared.map((view) => (
              <SelectItem key={view.id} value={view.id}>
                {view.name}
              </SelectItem>
            ))}
          </SelectGroup>
        )}
      </SelectContent>
    </Select>
  )
}

/** Configure the default Cases, Runs, and Sessions views for the workspace. */
export function WorkspaceDefaultViewsSettings({
  workspace,
}: WorkspaceDefaultViewsSettingsProps) {
  const { hasEntitlement } = useEntitlements()
  const caseAddonsEnabled = hasEntitlement("case_addons")
  const canReadCases = useScopeCheck("case:read") === true
  const canReadWorkflows = useScopeCheck("workflow:read") === true
  const canReadSessions = useScopeCheck("agent:read") === true

  const caseViews = useCaseViews(
    workspace.id,
    canReadCases && caseAddonsEnabled
  )
  const runViews = useSavedViews<WorkflowRunViewRead>(
    "runs",
    workspace.id,
    canReadWorkflows
  )
  const sessionViews = useSavedViews<AgentSessionViewRead>(
    "sessions",
    workspace.id,
    canReadSessions
  )

  const { updateWorkspace, isUpdating } = useWorkspaceSettings(
    workspace.id,
    undefined,
    { quiet: true }
  )

  function save(settings: WorkspaceSettingsUpdate) {
    void updateWorkspace({ settings }).catch(() => undefined)
  }

  return (
    <SettingsCard>
      <SettingsRow
        label={<Label htmlFor="default-case-view">Default cases view</Label>}
        description="View opened by default when navigating to Cases. Only built-in or workspace-shared views can be selected."
      >
        <DefaultViewSelect
          id="default-case-view"
          value={workspace.settings?.default_case_view_id ?? null}
          allLabel="All cases"
          builtins={caseViews.builtins}
          shared={caseViews.shared}
          disabled={isUpdating || caseViews.isLoading}
          onChange={(nextId) => save({ default_case_view_id: nextId })}
        />
      </SettingsRow>
      <SettingsRow
        label={<Label htmlFor="default-run-view">Default runs view</Label>}
        description="View opened by default when navigating to Runs. Only workspace-shared views can be selected."
      >
        <DefaultViewSelect
          id="default-run-view"
          value={workspace.settings?.default_run_view_id ?? null}
          allLabel="All runs"
          builtins={runViews.builtins}
          shared={runViews.shared}
          disabled={isUpdating || runViews.isLoading}
          onChange={(nextId) => save({ default_run_view_id: nextId })}
        />
      </SettingsRow>
      <SettingsRow
        label={
          <Label htmlFor="default-session-view">Default sessions view</Label>
        }
        description="View opened by default when navigating to Sessions. Only built-in or workspace-shared views can be selected."
      >
        <DefaultViewSelect
          id="default-session-view"
          value={workspace.settings?.default_session_view_id ?? null}
          allLabel="All sessions"
          builtins={sessionViews.builtins}
          shared={sessionViews.shared}
          disabled={isUpdating || sessionViews.isLoading}
          onChange={(nextId) => save({ default_session_view_id: nextId })}
        />
      </SettingsRow>
    </SettingsCard>
  )
}
