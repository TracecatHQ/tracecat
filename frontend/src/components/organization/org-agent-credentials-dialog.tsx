"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import { KeyIcon } from "lucide-react"
import { useEffect, useState } from "react"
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
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  getApiErrorCode,
  getApiErrorDetail,
  type TracecatApiError,
} from "@/lib/errors"
import {
  useProviderCredentialConfig,
  useProviderWorkloadIdentitySetup,
} from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { cn, copyToClipboard } from "@/lib/utils"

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

function isJsonCredentialField(fieldKey: string): boolean {
  return fieldKey === "GOOGLE_API_CREDENTIALS"
}

const AZURE_REGISTRATION_HINT =
  "In Microsoft Entra, open your app registration › Certificates & secrets › Federated credentials and add an Other issuer credential with these values."

const WORKLOAD_IDENTITY_REGISTRATION_HINTS: Record<string, string> = {
  openai:
    "In your OpenAI organization settings, add an identity provider for this issuer and grant a service account to the subject.",
  anthropic:
    "In the Claude Console, open Settings › Workload identity, add a custom OIDC issuer, then a federation rule that matches the subject and audience.",
  azure_openai: AZURE_REGISTRATION_HINT,
  azure_ai: AZURE_REGISTRATION_HINT,
}

function isFieldInAuthMethod(
  field: ProviderCredentialField,
  authMethod: ProviderAuthMethod
): boolean {
  return field.auth_method == null || field.auth_method === authMethod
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
  const hint = WORKLOAD_IDENTITY_REGISTRATION_HINTS[provider]

  return (
    <div className="space-y-3 rounded-md border p-3">
      <div className="space-y-1">
        <p className="text-sm font-medium">Trust Tracecat in {providerLabel}</p>
        {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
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
                // Anthropic takes the bare keys array; other providers take a JWKS document.
                provider === "anthropic"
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

export function AgentCredentialsDialog({
  provider,
  providerConfigured,
  isOpen,
  onClose,
  onSuccess,
}: AgentCredentialsDialogProps) {
  const [loading, setLoading] = useState(false)
  const [authMethod, setAuthMethod] = useState<ProviderAuthMethod>("api_key")
  const queryClient = useQueryClient()

  const { providerConfig, providerConfigLoading, providerConfigError } =
    useProviderCredentialConfig(provider)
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
      if (field.required === false) {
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
    if (isOpen && provider && providerConfig) {
      const defaults = Object.fromEntries(
        providerConfig.fields
          .filter((field) => field.default != null)
          .map((field) => [field.key, field.default ?? ""])
      )
      form.reset(defaults)
      setAuthMethod(providerConfig.auth_method ?? "api_key")
    }
  }, [isOpen, provider, providerConfig, form])

  const onSubmit = async (data: Record<string, string>) => {
    if (!provider || !providerConfig) return

    try {
      setLoading(true)
      form.clearErrors("root")
      const normalizedCredentials = Object.fromEntries(
        activeFields.map((field) => {
          const rawValue = data[field.key]
          return [field.key, rawValue?.trim() || ""]
        })
      )

      if (providerConfigured) {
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
      onClose()
    } catch (err) {
      const message =
        getApiErrorDetail(err) ?? "Couldn't save credentials. Please try again."
      switch (getApiErrorCode(err)) {
        case "provider_key_invalid":
        case "provider_key_access_denied":
        case "provider_federation_invalid": {
          const { field } = (err as TracecatApiError<{ field: string }>).body
            .detail!
          // Errors on fields this mode hides fall back to the form message.
          if (activeFields.some((activeField) => activeField.key === field)) {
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

  function renderCredentialInput(
    field: ProviderCredentialField,
    formField: ControllerRenderProps<Record<string, string>, string>
  ) {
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
          existingConfigured={false}
          hasError={Boolean(form.formState.errors[field.key])}
        />
      )
    }
    return (
      <Input
        placeholder={`Enter your ${field.label.toLowerCase()}`}
        type={field.type}
        {...formField}
      />
    )
  }

  if (!provider) return null

  const fieldsByKey = new Map(
    (providerConfig?.fields ?? []).map((field) => [field.key, field])
  )
  const layoutSections = provider ? getCredentialLayoutSections(provider) : []
  const fieldRows = providerConfig
    ? getCredentialFieldRows(activeFields, layoutSections)
    : []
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

        {providerConfigLoading ? (
          <div className="flex items-center justify-center py-8">
            <Spinner className="size-6" />
          </div>
        ) : providerConfigError || !providerConfig ? (
          <p className="text-sm text-destructive">
            {providerConfigError
              ? "Couldn't load credential settings. Please refresh and try again."
              : `Credentials configuration for ${provider} is not available.`}
          </p>
        ) : (
          <Form {...form}>
            <form
              onSubmit={form.handleSubmit(onSubmit)}
              className="flex min-h-0 flex-1 flex-col"
            >
              <DialogBody>
                {supportsWorkloadIdentity ? (
                  <div className="space-y-2">
                    <p className="text-sm font-medium">Authentication</p>
                    <Tabs
                      value={authMethod}
                      onValueChange={(value) => {
                        setAuthMethod(value as ProviderAuthMethod)
                        form.clearErrors()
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
                {supportsWorkloadIdentity &&
                authMethod === "workload_identity" ? (
                  <WorkloadIdentityTrustPanel
                    provider={provider}
                    providerLabel={dialogLabel}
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
                                  <FormLabel>
                                    {field.label}
                                    {field.required !== false && (
                                      <span className="ml-1 text-red-500">
                                        *
                                      </span>
                                    )}
                                  </FormLabel>
                                  <FormControl>
                                    {renderCredentialInput(field, formField)}
                                  </FormControl>
                                  <FormDescription>
                                    {field.description}
                                  </FormDescription>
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
              </DialogBody>
              <DialogFooter>
                <Button size="sm" type="submit" disabled={loading}>
                  {loading && <Spinner className="mr-2 size-4" />}
                  {loading ? "Saving…" : "Save credentials"}
                </Button>
              </DialogFooter>
            </form>
          </Form>
        )}
      </DialogContent>
    </Dialog>
  )
}
