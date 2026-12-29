"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import {
  AlertTriangleIcon,
  CheckCircle2Icon,
  EyeIcon,
  EyeOffIcon,
  LogsIcon,
  RotateCcwIcon,
  SendIcon,
  Trash2Icon,
  UnlinkIcon,
} from "lucide-react"
import { useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type { HeaderPatch } from "@/client/types.gen"
import { CodeEditor } from "@/components/editor/codemirror/code-editor"
import {
  buildMcpHeaderPatch,
  EMPTY_MCP_HEADER_DRAFT,
  type McpHeaderDraft,
  validateMcpHeaderDraft,
} from "@/components/integrations/mcp-header-draft"
import { McpHeadersEditor } from "@/components/integrations/mcp-headers-editor"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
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
import { useOrgAuditSettings } from "@/lib/hooks"
import { parseJson } from "@/lib/json"

const AUDIT_WEBHOOK_FORM_ID = "audit-webhook-form"

const auditDialogFormSchema = z
  .object({
    audit_webhook_url: z
      .string()
      .trim()
      .url({ message: "Enter a valid URL (https://...)" })
      .max(2048)
      .or(z.literal("")),
    audit_webhook_payload_attribute: z
      .string()
      .trim()
      .max(128, "Payload attribute must be 128 characters or fewer")
      .or(z.literal("")),
    custom_payload_json: z.string(),
    audit_webhook_verify_ssl: z.boolean(),
  })
  .superRefine((values, ctx) => {
    const trimmedPayload = values.custom_payload_json.trim()
    if (trimmedPayload === "") {
      return
    }

    try {
      const parsedPayload: unknown = JSON.parse(trimmedPayload)
      if (
        typeof parsedPayload !== "object" ||
        parsedPayload === null ||
        Array.isArray(parsedPayload)
      ) {
        throw new Error("payload must be a JSON object")
      }
    } catch {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message:
          'Custom payload must be a JSON object, e.g. { "event": "audit" }',
        path: ["custom_payload_json"],
      })
    }
  })

type AuditDialogFormValues = z.infer<typeof auditDialogFormSchema>
type AuditSettingsValues = {
  audit_webhook_url: string | null
  audit_webhook_custom_header_names?: string[]
  audit_webhook_custom_payload_keys?: string[]
  audit_webhook_payload_attribute?: string | null
  audit_webhook_verify_ssl?: boolean
  decryption_failed_keys?: string[]
}
type AuditSettingsUpdateBody = {
  audit_webhook_url?: string | null
  audit_webhook_custom_headers?: Record<string, string> | null
  audit_webhook_custom_header_patch?: HeaderPatch | null
  audit_webhook_custom_payload?: Record<string, unknown> | null
  audit_webhook_payload_attribute?: string | null
  audit_webhook_verify_ssl?: boolean
}

type StoredPayloadMode = "keep" | "replace" | "remove"

interface AuditSettingsFormProps {
  auditSettings: AuditSettingsValues | undefined
  auditSettingsIsLoading: boolean
  auditSettingsError: Error | null
  updateAuditSettings: (params: {
    requestBody: AuditSettingsUpdateBody
  }) => Promise<unknown>
  updateAuditSettingsIsPending: boolean
  revealCustomPayload: () => Promise<Record<string, unknown> | null>
  revealCustomPayloadIsPending: boolean
  testAuditWebhook: (params: { requestBody: AuditSettingsUpdateBody }) => void
  testAuditWebhookIsPending: boolean
  decryptFailureTitle?: string
}

const jsonObjectSchema = z.record(z.string(), z.unknown())

function parseCustomPayload(
  customPayloadJson: string
): Record<string, unknown> | null {
  const trimmedPayload = customPayloadJson.trim()
  if (trimmedPayload === "") {
    return null
  }

  const parsedPayload = parseJson(trimmedPayload)
  const result = jsonObjectSchema.safeParse(parsedPayload)
  if (!result.success) {
    throw new Error("Custom payload must be a JSON object")
  }
  return result.data
}

function formatCustomPayload(
  payload: Record<string, unknown> | null | undefined
): string {
  if (!payload) {
    return ""
  }
  return JSON.stringify(payload, null, 2)
}

function normalizePayloadAttribute(value: string | null | undefined): string {
  return value?.trim() ?? ""
}

function maskWebhookUrl(url: string): string {
  const trimmed = url.trim()
  if (trimmed === "") {
    return trimmed
  }

  try {
    const parsedUrl = new URL(trimmed)
    const pathSegments = parsedUrl.pathname.split("/").filter(Boolean)
    const lastPathSegment = pathSegments.at(-1)
    if (!lastPathSegment) {
      return `${parsedUrl.origin}/...`
    }
    return `${parsedUrl.origin}/.../${lastPathSegment}`
  } catch {
    if (trimmed.length <= 24) {
      return trimmed
    }
    return `${trimmed.slice(0, 18)}...${trimmed.slice(-6)}`
  }
}

export function AuditSettingsForm({
  auditSettings,
  auditSettingsIsLoading,
  auditSettingsError,
  updateAuditSettings,
  updateAuditSettingsIsPending,
  revealCustomPayload,
  revealCustomPayloadIsPending,
  testAuditWebhook,
  testAuditWebhookIsPending,
  decryptFailureTitle = "Unable to decrypt organization settings",
}: AuditSettingsFormProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  // Stored header values never reach the browser; per-header changes are
  // recorded here and merged server-side on save or test.
  const [headerDraft, setHeaderDraft] = useState<McpHeaderDraft>(
    EMPTY_MCP_HEADER_DRAFT
  )
  const [headerDraftError, setHeaderDraftError] = useState<string | null>(null)
  const [payloadMode, setPayloadMode] = useState<StoredPayloadMode>("keep")
  const [revealedPayload, setRevealedPayload] = useState<Record<
    string,
    unknown
  > | null>(null)

  const failedKeys = auditSettings?.decryption_failed_keys ?? []
  const currentWebhookUrl = auditSettings?.audit_webhook_url?.trim() ?? ""
  const storedHeaderNames =
    auditSettings?.audit_webhook_custom_header_names ?? []
  const hasStoredHeaders =
    storedHeaderNames.length > 0 ||
    failedKeys.includes("audit_webhook_custom_headers")
  const storedPayloadKeys =
    auditSettings?.audit_webhook_custom_payload_keys ?? []
  const hasStoredPayload = storedPayloadKeys.length > 0

  function handleHeaderDraftChange(draft: McpHeaderDraft) {
    setHeaderDraft(draft)
    setHeaderDraftError(null)
  }

  function handleWebhookUrlChange(nextRawUrl: string) {
    const nextTrimmed = nextRawUrl.trim()
    const nextUrlChanged =
      currentWebhookUrl !== "" &&
      nextTrimmed !== "" &&
      nextTrimmed !== currentWebhookUrl
    if (nextUrlChanged && Object.keys(headerDraft.replaced).length > 0) {
      const existingNames = new Set(
        headerDraft.added.map((row) => row.name.trim().toLowerCase())
      )
      const promoted = Object.entries(headerDraft.replaced)
        .filter(
          ([name, value]) =>
            value.trim() !== "" && !existingNames.has(name.toLowerCase())
        )
        .map(([name, value]) => ({
          id: `replaced-${name}`,
          name,
          value,
        }))
      setHeaderDraft({
        replaced: {},
        removed: [],
        added: [...headerDraft.added, ...promoted],
      })
      setHeaderDraftError(null)
    } else if (!nextUrlChanged && headerDraft.added.length > 0) {
      const storedByLower = new Map(
        storedHeaderNames.map((name) => [name.toLowerCase(), name])
      )
      const nextReplaced = { ...headerDraft.replaced }
      const remainingAdded: McpHeaderDraft["added"] = []
      let moved = false
      for (const row of headerDraft.added) {
        const storedName = storedByLower.get(row.name.trim().toLowerCase())
        if (storedName && !(storedName in nextReplaced)) {
          nextReplaced[storedName] = row.value
          moved = true
        } else {
          remainingAdded.push(row)
        }
      }
      if (moved) {
        setHeaderDraft({
          ...headerDraft,
          replaced: nextReplaced,
          removed: headerDraft.removed.filter(
            (name) => !(name in nextReplaced)
          ),
          added: remainingAdded,
        })
        setHeaderDraftError(null)
      }
    }
  }

  async function handleToggleRevealPayload() {
    if (revealedPayload !== null) {
      setRevealedPayload(null)
      return
    }
    try {
      const payload = await revealCustomPayload()
      setRevealedPayload(payload ?? {})
    } catch {
      // Error toast is handled by the mutation hook.
    }
  }

  const form = useForm<AuditDialogFormValues>({
    resolver: zodResolver(auditDialogFormSchema),
    defaultValues: {
      audit_webhook_url: "",
      audit_webhook_payload_attribute: "",
      custom_payload_json: "",
      audit_webhook_verify_ssl: true,
    },
  })
  const watchedUrl = form.watch("audit_webhook_url").trim()
  const formUrlIsEmpty = watchedUrl === ""
  const urlChanged =
    currentWebhookUrl !== "" &&
    watchedUrl !== "" &&
    watchedUrl !== currentWebhookUrl

  const buildUpdateBody = (
    data: AuditDialogFormValues
  ): AuditSettingsUpdateBody | null => {
    const nextUrl = data.audit_webhook_url.trim()
    if (nextUrl === "") {
      // Saving without a URL disconnects: clear the whole configuration so no
      // stale headers, payload, wrapper, or TLS override outlives the URL.
      return {
        audit_webhook_url: null,
        audit_webhook_custom_headers: null,
        audit_webhook_payload_attribute: null,
        audit_webhook_custom_payload: null,
        audit_webhook_verify_ssl: true,
      }
    }
    const isUrlChanged =
      currentWebhookUrl !== "" && nextUrl !== currentWebhookUrl
    const headerError = validateMcpHeaderDraft(
      headerDraft,
      isUrlChanged ? [] : storedHeaderNames,
      { required: false }
    )
    if (headerError) {
      setHeaderDraftError(headerError)
      return null
    }
    const headerUpdate: Partial<AuditSettingsUpdateBody> = {}
    if (isUrlChanged) {
      headerUpdate.audit_webhook_custom_headers =
        headerDraft.added.length > 0
          ? Object.fromEntries(
              headerDraft.added.map((row) => [
                row.name.trim(),
                row.value.trim(),
              ])
            )
          : null
    } else {
      const headerPatch = buildMcpHeaderPatch(headerDraft, storedHeaderNames)
      if (headerPatch) {
        headerUpdate.audit_webhook_custom_header_patch = headerPatch
      }
    }

    const payloadUpdate: Pick<
      AuditSettingsUpdateBody,
      "audit_webhook_custom_payload"
    > = {}
    if (!hasStoredPayload || payloadMode === "replace") {
      if (hasStoredPayload && data.custom_payload_json.trim() === "") {
        form.setError("custom_payload_json", {
          message:
            "Enter replacement JSON, or click Remove to delete the saved payload.",
        })
        return null
      }
      try {
        payloadUpdate.audit_webhook_custom_payload = parseCustomPayload(
          data.custom_payload_json
        )
      } catch {
        form.setError("custom_payload_json", {
          message:
            'Custom payload must be a JSON object, e.g. { "event": "audit" }',
        })
        return null
      }
    } else if (payloadMode === "remove") {
      payloadUpdate.audit_webhook_custom_payload = null
    }

    return {
      audit_webhook_url: nextUrl,
      ...headerUpdate,
      audit_webhook_payload_attribute:
        data.audit_webhook_payload_attribute.trim() === ""
          ? null
          : data.audit_webhook_payload_attribute.trim(),
      ...payloadUpdate,
      audit_webhook_verify_ssl: data.audit_webhook_verify_ssl,
    }
  }

  const onSubmit = async (data: AuditDialogFormValues) => {
    const requestBody = buildUpdateBody(data)
    if (!requestBody) {
      return
    }
    try {
      await updateAuditSettings({ requestBody })
      setDialogOpen(false)
    } catch {
      console.error("Failed to update audit settings")
    }
  }

  const onTestForm = (data: AuditDialogFormValues) => {
    const requestBody = buildUpdateBody(data)
    if (!requestBody?.audit_webhook_url) {
      return
    }
    testAuditWebhook({ requestBody })
  }

  const handleDisconnect = async () => {
    try {
      await updateAuditSettings({
        requestBody: {
          audit_webhook_url: null,
          audit_webhook_custom_headers: null,
          audit_webhook_payload_attribute: null,
          audit_webhook_custom_payload: null,
          audit_webhook_verify_ssl: true,
        },
      })
      setDialogOpen(false)
    } catch {
      console.error("Failed to reset audit settings")
    }
  }

  if (auditSettingsIsLoading) {
    return <CenteredSpinner />
  }
  if (auditSettingsError || !auditSettings) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading audit settings: ${auditSettingsError?.message || "Unknown error"}`}
      />
    )
  }

  const currentPayloadAttribute = normalizePayloadAttribute(
    auditSettings.audit_webhook_payload_attribute
  )
  const currentVerifySsl = auditSettings.audit_webhook_verify_ssl ?? true
  const customHeaderCount = storedHeaderNames.length
  const hasCustomPayload = hasStoredPayload
  const isConnected = currentWebhookUrl !== ""

  const connectionDescription = (() => {
    if (!isConnected) {
      return "Not connected"
    }

    const details = [maskWebhookUrl(currentWebhookUrl)]
    if (customHeaderCount > 0) {
      const suffix = customHeaderCount === 1 ? "header" : "headers"
      details.push(`${customHeaderCount} custom ${suffix}`)
    }
    if (hasCustomPayload) {
      details.push("Custom payload")
    }
    if (currentPayloadAttribute !== "") {
      details.push(`Payload key: ${currentPayloadAttribute}`)
    }
    if (!currentVerifySsl) {
      details.push("SSL verify off")
    }
    return details.join(" · ")
  })()

  const handleDialogOpenChange = (open: boolean) => {
    if (open) {
      form.reset({
        audit_webhook_url: currentWebhookUrl,
        custom_payload_json: "",
        audit_webhook_payload_attribute: currentPayloadAttribute,
        audit_webhook_verify_ssl: currentVerifySsl,
      })
      setHeaderDraft(EMPTY_MCP_HEADER_DRAFT)
      setHeaderDraftError(null)
      setPayloadMode(hasStoredPayload ? "keep" : "replace")
      setRevealedPayload(null)
    } else {
      setRevealedPayload(null)
    }
    setDialogOpen(open)
  }

  return (
    <>
      {failedKeys.length > 0 && (
        <Alert>
          <AlertTriangleIcon className="size-4 !text-destructive" />
          <AlertTitle className="text-destructive">
            {decryptFailureTitle}
          </AlertTitle>
          <AlertDescription>
            Failed to decrypt existing values for {failedKeys.join(", ")}.
            Please reconfigure and save these settings again.
          </AlertDescription>
        </Alert>
      )}

      <div className="flex flex-col gap-3 rounded-lg border p-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex min-w-0 items-center gap-3">
          {isConnected ? (
            <CheckCircle2Icon className="size-5 text-green-500" />
          ) : (
            <LogsIcon className="size-5 text-muted-foreground" />
          )}
          <div>
            <p className="text-sm font-medium">Audit logs endpoint</p>
            <p className="text-xs text-muted-foreground">
              {connectionDescription}
            </p>
          </div>
        </div>
        {isConnected ? (
          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => handleDialogOpenChange(true)}
            >
              Update
            </Button>
            <Button
              type="button"
              variant="destructive"
              size="sm"
              onClick={handleDisconnect}
              disabled={updateAuditSettingsIsPending}
            >
              <UnlinkIcon className="size-3.5" />
              <span className="sr-only">Disconnect audit logs endpoint</span>
            </Button>
          </div>
        ) : (
          <Button
            size="sm"
            variant="outline"
            onClick={() => handleDialogOpenChange(true)}
          >
            Connect
          </Button>
        )}
      </div>

      <Dialog open={dialogOpen} onOpenChange={handleDialogOpenChange}>
        <DialogContent size="xl" className="sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>
              {isConnected ? "Update audit webhook" : "Connect audit webhook"}
            </DialogTitle>
            <DialogDescription>
              Configure where audit events are delivered and set optional
              request options.
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="no-scrollbar min-h-0 flex-1 overflow-y-auto">
              <Form {...form}>
                <form
                  id={AUDIT_WEBHOOK_FORM_ID}
                  onSubmit={form.handleSubmit(onSubmit)}
                  className="space-y-6"
                >
                  <FormField
                    control={form.control}
                    name="audit_webhook_url"
                    render={({ field }) => (
                      <FormItem className="space-y-2">
                        <FormLabel>Audit webhook URL</FormLabel>
                        <FormDescription className="text-xs">
                          Provide an HTTPS endpoint to receive audit events.
                        </FormDescription>
                        <FormControl>
                          <Input
                            type="url"
                            placeholder="https://example.com/webhooks/audit"
                            {...field}
                            onChange={(event) => {
                              field.onChange(event)
                              handleWebhookUrlChange(event.target.value)
                            }}
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <div className="space-y-2">
                    <div className="space-y-1">
                      <p className="text-sm font-medium">Custom headers</p>
                      <p
                        className={
                          urlChanged && hasStoredHeaders
                            ? "text-xs font-medium text-foreground"
                            : "text-xs text-muted-foreground"
                        }
                      >
                        {urlChanged && hasStoredHeaders
                          ? "Changing the URL clears saved headers; enter them again."
                          : "POST request headers. Saved values stay hidden and are kept unless you replace or remove them."}
                      </p>
                    </div>
                    <McpHeadersEditor
                      storedNames={urlChanged ? [] : storedHeaderNames}
                      draft={headerDraft}
                      onChange={handleHeaderDraftChange}
                    />
                    {headerDraftError ? (
                      <p className="text-xs font-medium text-destructive">
                        {headerDraftError}
                      </p>
                    ) : null}
                  </div>

                  <FormField
                    control={form.control}
                    name="custom_payload_json"
                    render={({ field }) => (
                      <FormItem className="space-y-2">
                        <FormLabel>Custom payload (optional)</FormLabel>
                        <FormDescription className="text-xs">
                          JSON object merged into the default audit event
                          payload. Saved values stay hidden until revealed and
                          are kept unless you replace or remove them.
                        </FormDescription>
                        {hasStoredPayload && payloadMode !== "replace" ? (
                          <div className="rounded-md border px-3">
                            <div className="flex h-14 items-center gap-3">
                              {payloadMode === "keep" ? (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon"
                                  className="-ml-1.5 size-7 shrink-0 text-muted-foreground hover:text-foreground"
                                  onClick={handleToggleRevealPayload}
                                  disabled={revealCustomPayloadIsPending}
                                  aria-label={
                                    revealedPayload !== null
                                      ? "Hide custom payload"
                                      : "Show custom payload"
                                  }
                                  title={
                                    revealedPayload !== null
                                      ? "Hide custom payload"
                                      : "Show custom payload"
                                  }
                                >
                                  {revealedPayload !== null ? (
                                    <EyeOffIcon className="size-3.5" />
                                  ) : (
                                    <EyeIcon className="size-3.5" />
                                  )}
                                </Button>
                              ) : null}
                              <span
                                className={`min-w-0 flex-1 truncate font-mono text-xs ${
                                  payloadMode === "remove"
                                    ? "text-muted-foreground line-through"
                                    : "text-foreground"
                                }`}
                                title={storedPayloadKeys.join(", ")}
                              >
                                {storedPayloadKeys.join(", ")}
                              </span>
                              {payloadMode === "remove" ? (
                                <>
                                  <span className="shrink-0 text-xs text-muted-foreground">
                                    Removed on save
                                  </span>
                                  <Button
                                    type="button"
                                    variant="ghost"
                                    size="sm"
                                    className="h-7 shrink-0 px-2 text-xs"
                                    onClick={() => setPayloadMode("keep")}
                                  >
                                    <RotateCcwIcon className="mr-1 size-3" />
                                    Undo
                                  </Button>
                                </>
                              ) : (
                                <>
                                  <span className="shrink-0 text-xs text-muted-foreground">
                                    <span
                                      aria-hidden="true"
                                      className="mr-2 select-none tracking-widest"
                                    >
                                      ••••••••
                                    </span>
                                    Saved
                                  </span>
                                  <Button
                                    type="button"
                                    variant="ghost"
                                    size="sm"
                                    className="h-7 shrink-0 px-2 text-xs"
                                    onClick={() => {
                                      setPayloadMode("replace")
                                      setRevealedPayload(null)
                                      form.setValue("custom_payload_json", "")
                                      form.clearErrors("custom_payload_json")
                                    }}
                                  >
                                    Replace
                                  </Button>
                                  <Button
                                    type="button"
                                    variant="ghost"
                                    size="icon"
                                    className="size-7 shrink-0 text-muted-foreground hover:text-destructive"
                                    onClick={() => {
                                      setPayloadMode("remove")
                                      setRevealedPayload(null)
                                    }}
                                    aria-label="Remove custom payload"
                                  >
                                    <Trash2Icon className="size-3.5" />
                                  </Button>
                                </>
                              )}
                            </div>
                            {revealedPayload !== null &&
                            payloadMode === "keep" ? (
                              <pre className="mb-3 max-h-48 overflow-auto rounded bg-muted/50 p-2 font-mono text-xs text-foreground">
                                {formatCustomPayload(revealedPayload)}
                              </pre>
                            ) : null}
                          </div>
                        ) : (
                          <div className="space-y-2">
                            {hasStoredPayload ? (
                              <div className="flex items-center justify-between text-xs text-muted-foreground">
                                <span>
                                  Enter replacement JSON (saved keys:{" "}
                                  <span className="font-mono">
                                    {storedPayloadKeys.join(", ")}
                                  </span>
                                  )
                                </span>
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="sm"
                                  className="h-7 px-2 text-xs"
                                  onClick={() => {
                                    setPayloadMode("keep")
                                    form.setValue("custom_payload_json", "")
                                    form.clearErrors("custom_payload_json")
                                  }}
                                >
                                  Cancel
                                </Button>
                              </div>
                            ) : null}
                            <FormControl>
                              <CodeEditor
                                value={field.value}
                                onChange={field.onChange}
                                language="json"
                                wrapLongLines
                                className="font-mono text-xs [&_.cm-content]:text-xs [&_.cm-editor]:min-h-[120px]"
                              />
                            </FormControl>
                          </div>
                        )}
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="audit_webhook_payload_attribute"
                    render={({ field }) => (
                      <FormItem className="space-y-2">
                        <FormLabel>Payload attribute (optional)</FormLabel>
                        <FormDescription className="text-xs">
                          Wrap payload under this key (e.g. <code>event</code>).
                        </FormDescription>
                        <FormControl>
                          <Input
                            {...field}
                            placeholder="event"
                            autoComplete="off"
                          />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="audit_webhook_verify_ssl"
                    render={({ field }) => (
                      <FormItem className="flex flex-row items-center justify-between rounded-lg border p-4">
                        <FormLabel>Verify SSL certificate</FormLabel>
                        <FormControl>
                          <Switch
                            checked={field.value}
                            onCheckedChange={field.onChange}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </form>
              </Form>
            </div>
          </DialogBody>
          <DialogFooter>
            <Button
              size="sm"
              type="button"
              variant="outline"
              onClick={form.handleSubmit(onTestForm)}
              disabled={
                testAuditWebhookIsPending ||
                updateAuditSettingsIsPending ||
                formUrlIsEmpty
              }
              className="gap-2"
            >
              <SendIcon className="size-3.5" />
              {testAuditWebhookIsPending ? "Testing..." : "Test"}
            </Button>
            <Button
              size="sm"
              type="submit"
              form={AUDIT_WEBHOOK_FORM_ID}
              disabled={
                updateAuditSettingsIsPending || testAuditWebhookIsPending
              }
            >
              {updateAuditSettingsIsPending ? "Saving..." : "Save changes"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}

export function OrgSettingsAuditForm() {
  const {
    auditSettings,
    auditSettingsIsLoading,
    auditSettingsError,
    updateAuditSettings,
    updateAuditSettingsIsPending,
    revealCustomPayload,
    revealCustomPayloadIsPending,
    testAuditWebhook,
    testAuditWebhookIsPending,
  } = useOrgAuditSettings()

  return (
    <AuditSettingsForm
      auditSettings={auditSettings}
      auditSettingsIsLoading={auditSettingsIsLoading}
      auditSettingsError={auditSettingsError}
      updateAuditSettings={updateAuditSettings}
      updateAuditSettingsIsPending={updateAuditSettingsIsPending}
      revealCustomPayload={revealCustomPayload}
      revealCustomPayloadIsPending={revealCustomPayloadIsPending}
      testAuditWebhook={testAuditWebhook}
      testAuditWebhookIsPending={testAuditWebhookIsPending}
    />
  )
}
