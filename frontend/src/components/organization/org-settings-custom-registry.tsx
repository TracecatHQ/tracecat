"use client"

import { type SetStateAction, useState } from "react"
import { z } from "zod"
import type { GitSettingsRead, GitSettingsUpdate } from "@/client"
import { CenteredSpinner } from "@/components/loading/spinner"
import { OrgRegistryRepositoryRemoveSection } from "@/components/organization/org-registry-repository-remove"
import { OrgRegistrySshKeySection } from "@/components/organization/org-registry-ssh-key"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { CustomTagInput, type Tag } from "@/components/tags-input"
import { Label } from "@/components/ui/label"
import { validateGitSshUrl } from "@/lib/git"
import { useOrgGitSettings } from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"

export const gitFormSchema = z.object({
  git_allowed_domains: z.array(
    z.object({
      id: z.string(),
      text: z.string().min(1, "Cannot be empty"),
    })
  ),
  git_repo_url: z
    .string()
    .nullish()
    // Empty string signals removal
    .transform((url) => url?.trim() || null)
    .superRefine((url, ctx) => validateGitSshUrl(url, ctx)),
  git_repo_package_name: z
    .string()
    .nullish()
    // Empty string signals removal
    .transform((name) => name?.trim() || null),
})

/** Git repository settings for the custom registry, plus the SSH key used to clone it. */
export function OrgSettingsCustomRegistryForm() {
  const {
    gitSettings,
    gitSettingsIsLoading,
    gitSettingsError,
    updateGitSettings,
    updateGitSettingsIsPending,
  } = useOrgGitSettings()
  const queryClient = useQueryClient()
  const [tagInputKey, setTagInputKey] = useState(0)
  const tags = (gitSettings?.git_allowed_domains ?? ["github.com"]).map(
    (text, index) => ({ id: index.toString(), text })
  )

  async function save(requestBody: GitSettingsUpdate) {
    await updateGitSettings({ requestBody })
    queryClient.setQueryData<GitSettingsRead>(
      ["org-git-settings"],
      (current) => (current ? { ...current, ...requestBody } : current)
    )
  }

  function saveDomains(action: SetStateAction<Tag[]>) {
    const next = typeof action === "function" ? action(tags) : action
    const result = gitFormSchema.shape.git_allowed_domains.safeParse(next)
    if (!result.success) return
    const domains = result.data.map((tag) => tag.text)
    if (
      domains.length === tags.length &&
      domains.every((domain, index) => domain === tags[index].text)
    )
      return
    void save({ git_allowed_domains: domains }).catch(() => undefined)
  }

  if (gitSettingsIsLoading) return <CenteredSpinner />
  if (gitSettingsError || !gitSettings) {
    return (
      <p role="alert" className="text-sm text-destructive">
        {gitSettingsError?.message ?? "Could not load Git settings."}
      </p>
    )
  }

  return (
    <>
      <SettingsSection title="Git settings">
        <SettingsCard>
          <SettingsRow
            label={<Label htmlFor="org-git-url">Remote repository URL</Label>}
            description="Use a git+ssh URL; nested groups and custom ports are supported."
          >
            <AutoSaveInput
              id="org-git-url"
              normalize={(value) => value.trim()}
              placeholder="git+ssh://git@git.example.com/org/repo.git"
              value={gitSettings.git_repo_url ?? ""}
              validate={(value) =>
                gitFormSchema.shape.git_repo_url.safeParse(value).error
                  ?.issues[0]?.message
              }
              onSave={(value) => save({ git_repo_url: value.trim() || null })}
              disabled={updateGitSettingsIsPending}
              className="h-8 w-72"
            />
          </SettingsRow>
          <SettingsRow
            label={
              <Label htmlFor="org-git-package">Repository package name</Label>
            }
            description="Python package to load; defaults to the repository name."
          >
            <AutoSaveInput
              id="org-git-package"
              normalize={(value) => value.trim()}
              placeholder="package_name"
              value={gitSettings.git_repo_package_name ?? ""}
              onSave={(value) =>
                save({ git_repo_package_name: value.trim() || null })
              }
              disabled={updateGitSettingsIsPending}
              className="h-8 w-72"
            />
          </SettingsRow>
          <SettingsRow
            label={<Label htmlFor="org-git-domains">Allowed Git domains</Label>}
            description="Domains that can be used for Git operations."
          >
            <div
              className="w-72"
              onKeyDown={(event) => {
                if (event.key === "Escape") {
                  event.preventDefault()
                  setTagInputKey((key) => key + 1)
                }
              }}
            >
              <CustomTagInput
                key={tagInputKey}
                id="org-git-domains"
                placeholder="Enter a domain..."
                tags={tags}
                setTags={saveDomains}
                addTagsOnBlur
                disabled={updateGitSettingsIsPending}
              />
            </div>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>
      <OrgRegistrySshKeySection />
      <OrgRegistryRepositoryRemoveSection />
    </>
  )
}
