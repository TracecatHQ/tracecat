"use client"

import { z } from "zod"
import type { WorkspaceRead } from "@/client"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { useWorkspaceSettings } from "@/lib/hooks"

export const runtimeSettingsSchema = z
  .object({
    workflow_unlimited_timeout_enabled: z.boolean().optional(),
    workflow_default_timeout_seconds: z.number().optional(),
  })
  .superRefine((values, ctx) => {
    if (
      values.workflow_unlimited_timeout_enabled ||
      values.workflow_default_timeout_seconds === undefined ||
      values.workflow_default_timeout_seconds >= 1
    ) {
      return
    }

    ctx.addIssue({
      code: z.ZodIssueCode.custom,
      message: "Timeout must be at least 1 second",
      path: ["workflow_default_timeout_seconds"],
    })
  })

type RuntimeSettingsForm = z.infer<typeof runtimeSettingsSchema>

interface WorkspaceRuntimeSettingsProps {
  workspace: WorkspaceRead
}

export function buildRuntimeSettingsUpdate(values: RuntimeSettingsForm) {
  return {
    workflow_unlimited_timeout_enabled:
      values.workflow_unlimited_timeout_enabled,
    workflow_default_timeout_seconds:
      values.workflow_default_timeout_seconds ?? null,
  }
}

export function WorkspaceRuntimeSettings({
  workspace,
}: WorkspaceRuntimeSettingsProps) {
  const { updateWorkspace, isUpdating } = useWorkspaceSettings(
    workspace.id,
    undefined,
    { quiet: true }
  )
  const unlimited =
    workspace.settings?.workflow_unlimited_timeout_enabled ?? false
  const timeout = workspace.settings?.workflow_default_timeout_seconds || ""

  return (
    <SettingsCard>
      <SettingsRow
        label={
          <Label htmlFor="unlimited-timeout">Unlimited workflow timeout</Label>
        }
        description="Allow workflows to run without a timeout."
      >
        <Switch
          id="unlimited-timeout"
          checked={unlimited}
          disabled={isUpdating}
          onCheckedChange={(checked) => {
            if (checked !== unlimited) {
              void updateWorkspace({
                settings: { workflow_unlimited_timeout_enabled: checked },
              }).catch(() => undefined)
            }
          }}
        />
      </SettingsRow>
      <SettingsRow
        label={
          <Label htmlFor="default-timeout">Default workflow timeout</Label>
        }
        description="Default workflow timeout in seconds."
      >
        <div className="w-24">
          <AutoSaveInput
            id="default-timeout"
            type="number"
            min={1}
            placeholder="300"
            value={String(timeout)}
            normalize={(value) => (value === "" ? "" : String(Number(value)))}
            validate={(value) =>
              runtimeSettingsSchema.safeParse({
                workflow_default_timeout_seconds: value
                  ? Number(value)
                  : undefined,
              }).error?.issues[0]?.message
            }
            disabled={unlimited}
            onSave={async (value) => {
              await updateWorkspace({
                settings: buildRuntimeSettingsUpdate({
                  workflow_default_timeout_seconds: value
                    ? Number(value)
                    : undefined,
                }),
              })
            }}
          />
        </div>
      </SettingsRow>
    </SettingsCard>
  )
}
