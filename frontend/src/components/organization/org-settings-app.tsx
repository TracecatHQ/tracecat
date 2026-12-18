"use client"

import { CenteredSpinner } from "@/components/loading/spinner"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { useOrgAppSettings } from "@/lib/hooks"

const SWITCH_SETTINGS = [
  {
    key: "app_registry_validation_enabled",
    label: "Registry validation",
    description: "Validate actions against the registry.",
    defaultChecked: false,
  },
  {
    key: "app_workflow_export_enabled",
    label: "Workflow exports",
    description: "Allow users to export workflows.",
    defaultChecked: true,
  },
  {
    key: "app_create_workspace_on_register",
    label: "Create workspace on sign-up",
    description: "Create a workspace for new users when they sign up.",
    defaultChecked: false,
  },
  {
    key: "app_action_form_mode_enabled",
    label: "Action form mode",
    description: "Allow form mode as an alternative to YAML for action inputs.",
    defaultChecked: true,
  },
  {
    key: "app_workflow_compact_conditions_enabled",
    label: "Compact run if conditions",
    description: "Show run if conditions as icons on the workflow canvas.",
    defaultChecked: true,
  },
] as const

/** Application-wide behavior and workflow settings. */
export function OrgSettingsAppForm() {
  const {
    appSettings,
    appSettingsIsLoading,
    appSettingsError,
    updateAppSettings,
    updateAppSettingsIsPending,
  } = useOrgAppSettings()

  if (appSettingsIsLoading) {
    return <CenteredSpinner />
  }
  if (appSettingsError || !appSettings) {
    return (
      <p role="alert" className="text-sm text-destructive">
        Could not load application settings.
      </p>
    )
  }

  return (
    <SettingsCard>
      <SettingsRow
        label={
          <Label htmlFor="execution-limit">
            Workflow executions query limit
          </Label>
        }
        description="Maximum number of executions that can be queried at once."
      >
        <div className="w-28">
          <AutoSaveInput
            id="execution-limit"
            type="number"
            min={1}
            max={1000}
            required
            value={String(appSettings.app_executions_query_limit ?? 100)}
            normalize={(value) => (value === "" ? "" : String(Number(value)))}
            onSave={async (value) => {
              await updateAppSettings({
                requestBody: { app_executions_query_limit: Number(value) },
              })
            }}
          />
        </div>
      </SettingsRow>
      {SWITCH_SETTINGS.map(({ key, label, description, defaultChecked }) => (
        <SettingsRow
          key={key}
          label={<Label htmlFor={key}>{label}</Label>}
          description={description}
        >
          <Switch
            id={key}
            checked={appSettings[key] ?? defaultChecked}
            disabled={updateAppSettingsIsPending}
            onCheckedChange={(checked) => {
              if (checked !== (appSettings[key] ?? defaultChecked)) {
                void updateAppSettings({
                  requestBody: { [key]: checked },
                }).catch(() => undefined)
              }
            }}
          />
        </SettingsRow>
      ))}
    </SettingsCard>
  )
}
