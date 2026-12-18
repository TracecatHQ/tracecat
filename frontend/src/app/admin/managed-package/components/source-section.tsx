"use client"

import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import { toast } from "@/components/ui/use-toast"
import { getApiErrorDetail } from "@/lib/errors"
import { toastApiError, UUID_PATTERN } from "../managed-package-utils"
import { useManagedSource } from "../use-managed-package"

/** Shows the source workspace and lets an admin point it at another one. */
export function SourceSection() {
  const { source, isLoading, error, setSource, setSourcePending } =
    useManagedSource()
  async function saveSource(value: string) {
    try {
      await setSource(value.trim())
      toast({
        title: "Source updated",
        description: "The package now publishes from this workspace.",
      })
    } catch (err) {
      toastApiError("Failed to set source", err)
      throw err
    }
  }

  return (
    <SettingsSection title="Source">
      <SettingsCard>
        {isLoading && <SettingsRow label="Loading source..." />}
        {!isLoading && error && (
          <SettingsRow
            label={
              <span role="alert" className="text-destructive">
                {getApiErrorDetail(error) ?? "Failed to load the source."}
              </span>
            }
          />
        )}
        {source && (
          <>
            <SettingsRow label="Workspace ID">
              <code className="text-xs text-muted-foreground">
                {source.workspace_id}
              </code>
            </SettingsRow>
            <SettingsRow label="Organization ID">
              <code className="text-xs text-muted-foreground">
                {source.organization_id}
              </code>
            </SettingsRow>
            <SettingsRow label="Repository" description={source.git_repo_url} />
            <SettingsRow label="Provider">
              <span className="text-xs text-muted-foreground">
                {source.git_provider}
              </span>
            </SettingsRow>
          </>
        )}
        <SettingsRow
          label={
            <Label htmlFor="managed-source-workspace-id">
              {source ? "Change source workspace" : "Source workspace"}
            </Label>
          }
          description="Use a workspace ID with Git sync configured."
        >
          <AutoSaveInput
            id="managed-source-workspace-id"
            normalize={(value) => value.trim()}
            value={source?.workspace_id ?? ""}
            validate={(value) =>
              UUID_PATTERN.test(value.trim())
                ? undefined
                : "Enter a workspace ID (UUID)."
            }
            onSave={saveSource}
            placeholder="Workspace ID"
            disabled={isLoading || setSourcePending}
            className="h-8 w-72 font-mono"
          />
        </SettingsRow>
      </SettingsCard>
    </SettingsSection>
  )
}
