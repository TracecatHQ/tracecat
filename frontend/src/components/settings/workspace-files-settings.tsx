"use client"

import { X } from "lucide-react"
import { z } from "zod"
import type { WorkspaceRead } from "@/client"
import { AutoSaveInput } from "@/components/settings/auto-save-input"
import {
  SettingsCard,
  SettingsRow,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { useWorkspaceSettings } from "@/lib/hooks"

export const filesSettingsSchema = z.object({
  allowed_attachment_extensions: z
    .array(
      z.object({
        id: z.string(),
        text: z.string().trim().min(1, "Cannot be empty"),
      })
    )
    .optional(),
  allowed_attachment_mime_types: z
    .array(
      z.object({
        id: z.string(),
        text: z.string().trim().min(1, "Cannot be empty"),
      })
    )
    .optional(),
  validate_attachment_magic_number: z.boolean().optional(),
})

type FilesSettingsForm = z.infer<typeof filesSettingsSchema>

interface FilesSettingsUpdateOptions {
  inheritAttachmentExtensions?: boolean
  inheritAttachmentMimeTypes?: boolean
}

export function buildFilesSettingsUpdate(
  values: FilesSettingsForm,
  options: FilesSettingsUpdateOptions = {}
) {
  return {
    allowed_attachment_extensions: options.inheritAttachmentExtensions
      ? null
      : values.allowed_attachment_extensions === undefined
        ? undefined
        : values.allowed_attachment_extensions.length > 0
          ? values.allowed_attachment_extensions.map((ext) => ext.text)
          : null,
    allowed_attachment_mime_types: options.inheritAttachmentMimeTypes
      ? null
      : values.allowed_attachment_mime_types === undefined
        ? undefined
        : values.allowed_attachment_mime_types.length > 0
          ? values.allowed_attachment_mime_types.map((mime) => mime.text)
          : null,
    validate_attachment_magic_number: values.validate_attachment_magic_number,
  }
}

type AttachmentListKey =
  | "allowed_attachment_extensions"
  | "allowed_attachment_mime_types"

function AttachmentList({
  name,
  label,
  placeholder,
  values,
  disabled,
  onSave,
}: {
  name: AttachmentListKey
  label: string
  placeholder: string
  values: string[] | null | undefined
  disabled: boolean
  onSave: (values: string[] | null) => Promise<void>
}) {
  async function saveList(next: string[] | null) {
    const parsed = filesSettingsSchema.parse({
      [name]: next?.map((text) => ({ id: text, text })),
    })
    await onSave(buildFilesSettingsUpdate(parsed)[name] ?? null)
  }

  return (
    <div className="flex flex-col gap-2 px-4 py-3">
      <div className="flex items-center justify-between gap-3">
        <Label htmlFor={name}>{label}</Label>
        <Button
          variant="outline"
          size="sm"
          disabled={disabled || !values?.length}
          onClick={() => void saveList(null).catch(() => undefined)}
        >
          Reset to default
        </Button>
      </div>
      {values && values.length > 0 ? (
        <ul aria-label={label} className="flex flex-wrap gap-1.5">
          {values.map((value) => (
            <li
              key={value}
              className="inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-xs"
            >
              {value}
              <button
                type="button"
                aria-label={`Remove ${value}`}
                disabled={disabled}
                onClick={() =>
                  void saveList(values.filter((item) => item !== value)).catch(
                    () => undefined
                  )
                }
                className="rounded-sm p-0.5 text-muted-foreground hover:text-foreground"
              >
                <X className="size-3" />
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-xs text-muted-foreground">Using the default list.</p>
      )}
      <AutoSaveInput
        id={name}
        value=""
        normalize={(value) => value.trim()}
        placeholder={placeholder}
        readOnly={disabled}
        onSave={async (value) => {
          const next = values ?? []
          if (!next.includes(value)) {
            await saveList([...next, value])
          }
          return ""
        }}
      />
    </div>
  )
}

interface WorkspaceFilesSettingsProps {
  workspace: WorkspaceRead
}

/** Controls which file attachments the workspace accepts. */
export function WorkspaceFilesSettings({
  workspace,
}: WorkspaceFilesSettingsProps) {
  const { updateWorkspace, isUpdating } = useWorkspaceSettings(
    workspace.id,
    undefined,
    { quiet: true }
  )
  const settings = workspace.settings
  const validateFileContent = settings?.validate_attachment_magic_number ?? true

  return (
    <SettingsCard>
      <AttachmentList
        name="allowed_attachment_extensions"
        label="Allowed file extensions"
        placeholder="Add an extension, e.g. .pdf"
        values={settings?.allowed_attachment_extensions}
        disabled={isUpdating}
        onSave={async (values) => {
          await updateWorkspace({
            settings: { allowed_attachment_extensions: values },
          })
        }}
      />
      <AttachmentList
        name="allowed_attachment_mime_types"
        label="Allowed MIME types"
        placeholder="Add a MIME type, e.g. application/pdf"
        values={settings?.allowed_attachment_mime_types}
        disabled={isUpdating}
        onSave={async (values) => {
          await updateWorkspace({
            settings: { allowed_attachment_mime_types: values },
          })
        }}
      />
      <SettingsRow
        label={
          <Label htmlFor="validate-file-content">Validate file content</Label>
        }
        description="Check that uploaded files match their declared type."
      >
        <Switch
          id="validate-file-content"
          checked={validateFileContent}
          disabled={isUpdating}
          onCheckedChange={(checked) => {
            if (checked !== validateFileContent) {
              void updateWorkspace({
                settings: { validate_attachment_magic_number: checked },
              }).catch(() => undefined)
            }
          }}
        />
      </SettingsRow>
    </SettingsCard>
  )
}
