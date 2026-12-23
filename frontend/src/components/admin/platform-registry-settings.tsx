"use client"

import { z } from "zod"
import type { PlatformRegistrySettingsUpdate } from "@/client"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Label } from "@/components/ui/label"
import { toast } from "@/components/ui/use-toast"
import { useAdminRegistrySettings } from "@/hooks/use-admin"
import { validateGitSshUrl } from "@/lib/git"
import { useQueryClient } from "@/lib/query"

const repositoryUrl = z
  .string()
  .superRefine((value, ctx) => validateGitSshUrl(value || null, ctx))

/** Default repository and Git domains for the platform registry. */
export function PlatformRegistrySettings() {
  const { settings, isLoading, updateSettings, updatePending } =
    useAdminRegistrySettings()
  const queryClient = useQueryClient()

  async function save(patch: PlatformRegistrySettingsUpdate) {
    try {
      const updated = await updateSettings(patch)
      queryClient.setQueryData(["admin", "registry", "settings"], updated)
      toast({
        title: "Settings updated",
        description: "Registry settings have been saved.",
      })
      return updated
    } catch (error) {
      console.error("Failed to update settings", error)
      toast({
        title: "Failed to update settings",
        description: "Please try again.",
        variant: "destructive",
      })
      throw error
    }
  }

  if (isLoading) return <CenteredSpinner />

  return (
    <SettingsSection title="Repository">
      <SettingsCard>
        <SettingsRow
          label={<Label htmlFor="platform-git-url">Git repository URL</Label>}
          description="Default Git repository for the registry."
        >
          <AutoSaveInput
            id="platform-git-url"
            placeholder="git+ssh://git@git.example.com/org/repo.git"
            value={settings?.git_repo_url ?? ""}
            validate={(value) =>
              repositoryUrl.safeParse(value).error?.issues[0]?.message
            }
            onSave={async (value) =>
              (await save({ git_repo_url: value || null })).git_repo_url ?? ""
            }
            disabled={updatePending}
            className="h-8 w-72"
          />
        </SettingsRow>
        <SettingsRow
          label={<Label htmlFor="platform-git-package">Package name</Label>}
          description="Package to load from the repository."
        >
          <AutoSaveInput
            id="platform-git-package"
            placeholder="my-registry"
            value={settings?.git_repo_package_name ?? ""}
            onSave={async (value) =>
              (await save({ git_repo_package_name: value || null }))
                .git_repo_package_name ?? ""
            }
            disabled={updatePending}
            className="h-8 w-72"
          />
        </SettingsRow>
        <SettingsRow
          label={<Label htmlFor="platform-git-domains">Allowed domains</Label>}
          description="Separate allowed Git domains with commas."
        >
          <AutoSaveInput
            id="platform-git-domains"
            placeholder="github.com, gitlab.com"
            value={settings?.git_allowed_domains?.join(", ") ?? ""}
            onSave={async (value) => {
              const updated = await save({
                git_allowed_domains: value
                  ? value
                      .split(",")
                      .map((domain) => domain.trim())
                      .filter(Boolean)
                  : null,
              })
              return updated.git_allowed_domains?.join(", ") ?? ""
            }}
            disabled={updatePending}
            className="h-8 w-72"
          />
        </SettingsRow>
      </SettingsCard>
    </SettingsSection>
  )
}
