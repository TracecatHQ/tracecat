"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { KeyIcon } from "lucide-react"
import { type ReactNode, useEffect, useState } from "react"
import { type ControllerRenderProps, useForm } from "react-hook-form"
import { z } from "zod"
import {
  agentCreateProviderCredentials,
  agentUpdateProviderCredentials,
  type ProviderAuthMethod,
  type ProviderCredentialField,
} from "@/client"
import { CopyButton } from "@/components/copy-button"
import { Spinner } from "@/components/loading/spinner"
import { ServiceAccountJsonUploader } from "@/components/service-account-json-uploader"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  getApiErrorCode,
  getApiErrorDetail,
  getApiErrorField,
} from "@/lib/errors"
import {
  useProviderCredentialConfig,
  useProviderWorkloadIdentitySetup,
} from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { cn, copyToClipboard } from "@/lib/utils"

/** Props for the provider credentials form. */
export interface AgentCredentialsFormProps {
  provider: string
  providerConfigured: boolean
  onSuccess: () => Promise<void> | void
  layout?: "dialog" | "inline"
  submitLabel?: string
  submitClassName?: string
  formId?: string
  hideSubmit?: boolean
  onPendingChange?: (pending: boolean) => void
  onReadyChange?: (ready: boolean) => void
  /** Saves the values in place of the organization credentials. */
  onSave?: (values: AgentCredentialsValues) => Promise<void>
  /** Blank values keep the stored ones, so no field is required. */
  valuesOptional?: boolean
  /** The auth method to start on, in place of the organization's. */
  initialAuthMethod?: ProviderAuthMethod
  /** Fields shown above the credential fields. */
  leadingFields?: ReactNode
  /** Actions shown before the submit button in the dialog footer. */
  footerActions?: ReactNode
  submitDisabled?: boolean
  /** Stored optional fields the admin may remove; removed fields are left out on save. */
  removableKeys?: readonly string[]
}

/** Credential values and auth method the form submits. */
export interface AgentCredentialsValues {
  credentials: Record<string, string>
  authMethod: ProviderAuthMethod
}

interface AgentCredentialsDialogProps {
  provider: string | null
  providerConfigured: boolean
  isOpen: boolean
  onClose: () => void
  onSuccess: () => Promise<void> | void
}

interface CredentialLayoutSection {
  title?: string
  description?: string
  rows: string[][]
}

const KEEP_VALUE = "__keep__"

function isJsonCredentialField(fieldKey: string): boolean {
  return fieldKey === "GOOGLE_API_CREDENTIALS"
}

function isFieldInAuthMethod(
  field: ProviderCredentialField,
  authMethod: ProviderAuthMethod
): boolean {
  return field.auth_method == null || field.auth_method === authMethod
}

function isProviderAuthMethod(value: string): value is ProviderAuthMethod {
  return value === "api_key" || value === "workload_identity"
}

function WorkloadIdentityTrustPanel({
  provider,
  providerLabel,
}: {
  provider: string
  providerLabel: string
}) {
  const {
    workloadIdentitySetup,
    workloadIdentitySetupLoading,
    workloadIdentitySetupError,
  } = useProviderWorkloadIdentitySetup(provider)

  if (workloadIdentitySetupLoading) {
    return (
      <div className="flex items-center justify-center py-4">
        <Spinner className="size-4" />
      </div>
    )
  }
  if (workloadIdentitySetupError || !workloadIdentitySetup) {
    return (
      <p className="text-sm text-destructive">
        Couldn&apos;t load workload identity settings. Please refresh and try
        again.
      </p>
    )
  }

  const rows = [
    { label: "Issuer URL", value: workloadIdentitySetup.issuer_url },
    { label: "Subject", value: workloadIdentitySetup.subject },
    { label: "Audience", value: workloadIdentitySetup.audience },
  ]

  return (
    <div className="space-y-3 rounded-md border p-3">
      <div className="space-y-1">
        <p className="text-sm font-medium">Trust Tracecat in {providerLabel}</p>
        <p className="text-xs text-muted-foreground">
          {workloadIdentitySetup.registration_hint}
        </p>
        <p className="text-xs text-muted-foreground">
          Saving removes any stored API key or client secret.
        </p>
      </div>
      <dl className="space-y-2">
        {rows.map((row) => (
          <div
            key={row.label}
            className="grid grid-cols-[6rem_minmax(0,1fr)_auto] items-center gap-2"
          >
            <dt className="text-xs text-muted-foreground">{row.label}</dt>
            <dd className="truncate font-mono text-xs" title={row.value}>
              {row.value}
            </dd>
            <CopyButton
              value={row.value}
              toastMessage={`Copied ${row.label.toLowerCase()}`}
              tooltipMessage={`Copy ${row.label.toLowerCase()}`}
              className="size-6"
            />
          </div>
        ))}
      </dl>
      {workloadIdentitySetup.jwks_paste_format ? (
        <div className="flex items-center justify-between gap-2">
          <p className="text-xs text-muted-foreground">
            Can&apos;t reach this deployment from the internet? Paste the public
            keys into the issuer instead.
          </p>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="shrink-0"
            onClick={() =>
              copyToClipboard({
                value: JSON.stringify(
                  workloadIdentitySetup.jwks_paste_format === "keys_array"
                    ? workloadIdentitySetup.jwks_keys
                    : { keys: workloadIdentitySetup.jwks_keys },
                  null,
                  2
                ),
                message: "Copied JWKS",
              })
            }
          >
            Copy JWKS
          </Button>
        </div>
      ) : null}
    </div>
  )
}

function getCredentialLayoutSections(
  provider: string
): CredentialLayoutSection[] {
  if (provider === "bedrock") {
    return [
      {
        title: "Authentication",
        description:
          "Use either AWS access keys or a Bedrock bearer token for this provider.",
        rows: [
          ["AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME"],
          ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"],
          ["AWS_BEARER_TOKEN_BEDROCK"],
        ],
      },
      {
        title: "Request defaults",
        description:
          "Set the required region and optional fallback targets for Bedrock routing.",
        rows: [["AWS_REGION"], ["AWS_MODEL_ID", "AWS_INFERENCE_PROFILE_ID"]],
      },
    ]
  }

  return []
}

function getCredentialFieldRows(
  providerFields: { key: string }[],
  layoutSections: CredentialLayoutSection[]
): CredentialLayoutSection[] {
  if (layoutSections.length === 0) {
    return [
      {
        rows: providerFields.map((field) => [field.key]),
      },
    ]
  }

  const placedFieldKeys = new Set(
    layoutSections.flatMap((section) => section.rows.flat())
  )
  const unplacedRows = providerFields
    .filter((field) => !placedFieldKeys.has(field.key))
    .map((field) => [field.key])

  if (unplacedRows.length === 0) {
    return layoutSections
  }
  return [
    ...layoutSections,
    {
      rows: unplacedRows,
    },
  ]
}

/** Collect and save credentials for a single provider. */
export function AgentCredentialsForm({
  provider,
  providerConfigured,
  onSuccess,
  layout = "dialog",
  submitLabel = "Save credentials",
  submitClassName,
  formId,
  hideSubmit = false,
  onPendingChange,
  onReadyChange,
  onSave,
  valuesOptional = false,
  initialAuthMethod,
  leadingFields,
  footerActions,
  submitDisabled = false,
  removableKeys = [],
}: AgentCredentialsFormProps) {
  const [loading, setLoading] = useState(false)
  const [removed, setRemoved] = useState<ReadonlySet<string>>(new Set())
  const [selectedAuthMethod, setSelectedAuthMethod] = useState<{
    provider: string
    method: ProviderAuthMethod
  } | null>(null)
  const queryClient = useQueryClient()

  const { providerConfig, providerConfigLoading, providerConfigError } =
    useProviderCredentialConfig(provider)
  const authMethod: ProviderAuthMethod =
    (selectedAuthMethod?.provider === provider
      ? selectedAuthMethod.method
      : null) ??
    initialAuthMethod ??
    providerConfig?.auth_method ??
    "api_key"
  const supportsWorkloadIdentity =
    providerConfig?.supports_workload_identity ?? false
  // Providers without workload identity have no tagged fields, so all show.
  const activeFields = (providerConfig?.fields ?? []).filter((field) =>
    isFieldInAuthMethod(field, authMethod)
  )

  const getCredentialsSchema = () => {
    if (!providerConfig?.fields) {
      return z.object({})
    }

    const schemaFields: Record<
      string,
      z.ZodString | z.ZodOptional<z.ZodString>
    > = {}
    for (const field of activeFields) {
      if (field.required === false || valuesOptional) {
        schemaFields[field.key] = z.string().optional()
      } else {
        schemaFields[field.key] = z
          .string()
          .min(1, `${field.label} is required`)
      }
    }
    return z.object(schemaFields)
  }

  const form = useForm<Record<string, string>>({
    resolver:
      provider && providerConfig
        ? zodResolver(getCredentialsSchema())
        : undefined,
  })

  useEffect(() => {
    if (provider && providerConfig) {
      // A default would overwrite the stored value it stands in for.
      const defaults = Object.fromEntries(
        providerConfig.fields.map((field) => [
          field.key,
          valuesOptional ? "" : (field.default ?? ""),
        ])
      )
      form.reset(defaults)
    }
  }, [provider, providerConfig, form, valuesOptional])

  useEffect(() => {
    onPendingChange?.(loading)
  }, [loading, onPendingChange])

  useEffect(() => {
    onReadyChange?.(
      Boolean(providerConfig && !providerConfigLoading && !providerConfigError)
    )
  }, [
    onReadyChange,
    providerConfig,
    providerConfigError,
    providerConfigLoading,
  ])

  const onSubmit = async (data: Record<string, string>) => {
    if (!provider || !providerConfig) return

    try {
      setLoading(true)
      form.clearErrors("root")
      const normalizedCredentials = Object.fromEntries(
        activeFields
          .filter((field) => !removed.has(field.key))
          .map((field) => {
            const rawValue = data[field.key]
            return [field.key, rawValue?.trim() || ""]
          })
      )

      if (onSave) {
        await onSave({
          credentials: normalizedCredentials,
          authMethod,
        })
      } else if (providerConfigured) {
        await agentUpdateProviderCredentials({
          provider,
          requestBody: {
            credentials: normalizedCredentials,
            auth_method: authMethod,
          },
        })
      } else {
        await agentCreateProviderCredentials({
          requestBody: {
            provider,
            credentials: normalizedCredentials,
            auth_method: authMethod,
          },
        })
      }

      await queryClient.invalidateQueries({
        queryKey: ["agent-provider-credential-config", provider],
      })
      await onSuccess()
    } catch (err) {
      const message =
        getApiErrorDetail(err) ?? "Couldn't save credentials. Please try again."
      switch (getApiErrorCode(err)) {
        case "provider_key_invalid":
        case "provider_key_access_denied":
        case "provider_federation_invalid": {
          const field = getApiErrorField(err)
          // Errors on fields this mode hides fall back to the form message.
          if (
            field &&
            activeFields.some((activeField) => activeField.key === field)
          ) {
            form.setError(
              field,
              { type: "server", message },
              { shouldFocus: true }
            )
          } else {
            form.setError("root", { type: "server", message })
          }
          break
        }
        default:
          form.setError("root", { type: "server", message })
      }
    } finally {
      setLoading(false)
    }
  }

  function toggleRemoved(key: string) {
    const next = new Set(removed)
    if (!next.delete(key)) {
      next.add(key)
      form.setValue(key, "")
    }
    setRemoved(next)
  }

  function renderCredentialInput(
    field: ProviderCredentialField,
    formField: ControllerRenderProps<Record<string, string>, string>
  ) {
    if (field.type === "boolean" && valuesOptional) {
      // Stored values are never read back, so an untouched field must say it keeps them.
      return (
        <Select
          value={formField.value || KEEP_VALUE}
          onValueChange={(value) =>
            formField.onChange(value === KEEP_VALUE ? "" : value)
          }
        >
          <SelectTrigger className="h-9" aria-label={field.label}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={KEEP_VALUE}>Keep current</SelectItem>
            <SelectItem value="true">On</SelectItem>
            <SelectItem value="false">Off</SelectItem>
          </SelectContent>
        </Select>
      )
    }
    if (field.type === "boolean") {
      return (
        <div className="flex h-9 items-center">
          <Switch
            checked={formField.value === "true"}
            onCheckedChange={(checked) =>
              formField.onChange(checked ? "true" : "false")
            }
          />
        </div>
      )
    }
    if (isJsonCredentialField(field.key)) {
      return (
        <ServiceAccountJsonUploader
          value={formField.value ?? ""}
          onChange={formField.onChange}
          onError={(message) => {
            form.setError(field.key, {
              type: "manual",
              message,
            })
          }}
          onClearError={() => {
            form.clearErrors(field.key)
          }}
          placeholder="Drag & drop the JSON key (.json) or choose a file"
          existingConfigured={valuesOptional}
          hasError={Boolean(form.formState.errors[field.key])}
        />
      )
    }
    return (
      <Input
        placeholder={
          valuesOptional
            ? "Leave blank to keep the current value"
            : `Enter your ${field.label.toLowerCase()}`
        }
        type={field.type}
        {...formField}
        value={formField.value ?? ""}
      />
    )
  }

  if (providerConfigLoading) {
    return (
      <div className="flex items-center justify-center py-6">
        <Spinner className="size-5" />
      </div>
    )
  }

  if (providerConfigError || !providerConfig) {
    return (
      <p className="text-sm text-destructive">
        {providerConfigError
          ? "Couldn't load credential settings. Please refresh and try again."
          : `Credentials configuration for ${provider} is not available.`}
      </p>
    )
  }

  const fieldsByKey = new Map(
    providerConfig.fields.map((field) => [field.key, field])
  )
  const layoutSections = getCredentialLayoutSections(provider)
  const fieldRows = getCredentialFieldRows(activeFields, layoutSections)

  const fieldsContent = (
    <>
      {leadingFields}
      {supportsWorkloadIdentity ? (
        <div className="space-y-2">
          <p className="text-sm font-medium">Authentication</p>
          <Tabs
            value={authMethod}
            onValueChange={(value) => {
              if (isProviderAuthMethod(value)) {
                setSelectedAuthMethod({ provider, method: value })
                form.clearErrors()
              }
            }}
          >
            <TabsList className="grid w-full grid-cols-2">
              <TabsTrigger value="api_key" disableUnderline>
                API key
              </TabsTrigger>
              <TabsTrigger value="workload_identity" disableUnderline>
                Workload identity
              </TabsTrigger>
            </TabsList>
          </Tabs>
        </div>
      ) : null}
      {supportsWorkloadIdentity && authMethod === "workload_identity" ? (
        <WorkloadIdentityTrustPanel
          provider={provider}
          providerLabel={providerConfig.label}
        />
      ) : null}
      {fieldRows.map((section, sectionIndex) => (
        <div
          className="space-y-4"
          key={section.title ?? `section-${sectionIndex}`}
        >
          {section.title ? (
            <div className="space-y-1">
              <p className="text-sm font-medium">{section.title}</p>
              {section.description ? (
                <p className="text-xs text-muted-foreground">
                  {section.description}
                </p>
              ) : null}
            </div>
          ) : null}
          {section.rows.map((row, rowIndex) => {
            const rowFields = row
              .map((fieldKey) => fieldsByKey.get(fieldKey))
              .filter((field) => field !== undefined)

            if (!rowFields.length) {
              return null
            }

            return (
              <div
                className={cn(
                  "grid gap-4",
                  rowFields.length > 1 && "sm:grid-cols-2"
                )}
                key={`${sectionIndex}-${rowIndex}`}
              >
                {rowFields.map((field) => (
                  <FormField
                    key={field.key}
                    control={form.control}
                    name={field.key}
                    render={({ field: formField }) => (
                      <FormItem>
                        <div className="flex items-center justify-between gap-2">
                          <FormLabel>
                            {field.label}
                            {field.required !== false && !valuesOptional && (
                              <span className="ml-1 text-red-500">*</span>
                            )}
                          </FormLabel>
                          {valuesOptional &&
                          field.required === false &&
                          removableKeys.includes(field.key) ? (
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              className="h-6 px-2 text-xs"
                              onClick={() => toggleRemoved(field.key)}
                            >
                              {removed.has(field.key) ? "Keep" : "Remove"}
                            </Button>
                          ) : null}
                        </div>
                        <FormControl>
                          {removed.has(field.key) ? (
                            <Input
                              disabled
                              aria-label={field.label}
                              placeholder="Removed when you save"
                              value=""
                            />
                          ) : (
                            renderCredentialInput(field, formField)
                          )}
                        </FormControl>
                        <FormDescription>{field.description}</FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                ))}
              </div>
            )
          })}
        </div>
      ))}

      {form.formState.errors.root && (
        <p className="text-sm text-destructive">
          {form.formState.errors.root.message}
        </p>
      )}
    </>
  )

  const submitButton = (
    <Button
      size="sm"
      type="submit"
      disabled={loading || submitDisabled}
      className={submitClassName}
    >
      {loading && <Spinner className="mr-2 size-4" />}
      {loading ? "Saving…" : submitLabel}
    </Button>
  )
  const showSubmitButton = layout !== "inline" || !hideSubmit

  return (
    <Form {...form}>
      <form
        id={formId}
        onSubmit={form.handleSubmit(onSubmit)}
        className={
          layout === "dialog"
            ? "flex min-h-0 flex-1 flex-col"
            : "flex flex-col gap-3"
        }
      >
        {layout === "dialog" ? (
          <>
            <DialogBody>{fieldsContent}</DialogBody>
            <DialogFooter>
              {footerActions}
              {submitButton}
            </DialogFooter>
          </>
        ) : (
          <>
            <div className="space-y-3">{fieldsContent}</div>
            {showSubmitButton && (
              <div className="flex items-center justify-end gap-2">
                {submitButton}
              </div>
            )}
          </>
        )}
      </form>
    </Form>
  )
}

export function AgentCredentialsDialog({
  provider,
  providerConfigured,
  isOpen,
  onClose,
  onSuccess,
}: AgentCredentialsDialogProps) {
  const { providerConfig } = useProviderCredentialConfig(provider)

  if (!provider) return null

  const dialogLabel = providerConfig?.label ?? provider

  return (
    <Dialog open={isOpen} onOpenChange={onClose}>
      <DialogContent size="md" className="sm:max-w-[425px]">
        <DialogHeader>
          <DialogTitle className="flex items-center space-x-2">
            <KeyIcon className="size-5" />
            <span>Configure {dialogLabel} credentials</span>
          </DialogTitle>
          <DialogDescription>
            Enter your {dialogLabel} credentials to enable AI model access for
            your organization.
          </DialogDescription>
        </DialogHeader>

        <AgentCredentialsForm
          provider={provider}
          providerConfigured={providerConfigured}
          onSuccess={async () => {
            await onSuccess()
            onClose()
          }}
        />
      </DialogContent>
    </Dialog>
  )
}
