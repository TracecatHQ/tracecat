"use client"

import { z } from "zod"
import type { WorkspaceRead } from "@/client"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import { useWorkspaceSettings } from "@/lib/hooks"

export const generalSettingsSchema = z.object({
  name: z.string().trim().min(1, "Workspace name is required"),
})

interface WorkspaceGeneralSettingsProps {
  workspace: WorkspaceRead
}

export function WorkspaceGeneralSettings({
  workspace,
}: WorkspaceGeneralSettingsProps) {
  const { updateWorkspace } = useWorkspaceSettings(workspace.id, undefined, {
    quiet: true,
  })

  return (
    <SettingsCard>
      <SettingsRow
        label={<Label htmlFor="workspace-name">Name</Label>}
        description="Shown in the workspace switcher."
      >
        <div className="w-48 sm:w-64">
          <AutoSaveInput
            id="workspace-name"
            value={workspace.name}
            normalize={(name) => name.trim()}
            validate={(name) => {
              const result = generalSettingsSchema.safeParse({ name })
              return result.error?.issues[0]?.message
            }}
            onSave={async (name) => (await updateWorkspace({ name })).name}
            placeholder="Enter workspace name"
          />
        </div>
      </SettingsRow>
    </SettingsCard>
  )
}
