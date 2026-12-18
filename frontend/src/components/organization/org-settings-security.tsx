"use client"

import { zodResolver } from "@hookform/resolvers/zod"
import {
  CheckCircle2Icon,
  PencilIcon,
  PlusIcon,
  Trash2Icon,
  XCircleIcon,
} from "lucide-react"
import { useState } from "react"
import { useForm } from "react-hook-form"
import { z } from "zod"
import type {
  IPAllowlist,
  IPAllowlistCheckRequest,
  IPAllowlistCheckResult,
  SecuritySettingsRead,
  SecuritySettingsUpdate,
} from "@/client"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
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
import { Label } from "@/components/ui/label"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { useOrgSecuritySettings } from "@/hooks/use-org-security-settings"
import type { TracecatApiError } from "@/lib/errors"

const IPV4_CIDR_PATTERN =
  /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}(\/(3[0-2]|[12]?\d))?$/
const IPV6_CIDR_PATTERN = /^[0-9a-fA-F:]+(\/(12[0-8]|1[01]\d|[1-9]?\d))?$/
const MAX_ALLOWLISTS = 100
const MAX_CIDRS_PER_ALLOWLIST = 50

function isValidCidr(value: string): boolean {
  if (IPV4_CIDR_PATTERN.test(value)) {
    return true
  }
  return value.includes(":") && IPV6_CIDR_PATTERN.test(value)
}

function parseCidrLines(text: string): string[] {
  return text
    .split(/[\n,]/)
    .map((line) => line.trim())
    .filter((line) => line !== "")
}

const allowlistFormSchema = z.object({
  name: z.string().trim().min(1, "Name is required").max(100),
  description: z.string().trim().max(500).optional(),
  cidrs: z
    .string()
    .refine((text) => parseCidrLines(text).length > 0, {
      message: "Add at least one IP address or CIDR range",
    })
    .refine((text) => parseCidrLines(text).length <= MAX_CIDRS_PER_ALLOWLIST, {
      message: `At most ${MAX_CIDRS_PER_ALLOWLIST} ranges per allowlist`,
    })
    .refine((text) => parseCidrLines(text).every(isValidCidr), {
      message: "Every line must be a valid IPv4/IPv6 address or CIDR range",
    }),
})

type AllowlistFormValues = z.infer<typeof allowlistFormSchema>

export interface IPAllowlistSettingsFormProps {
  securitySettings?: SecuritySettingsRead
  securitySettingsIsLoading: boolean
  securitySettingsError: TracecatApiError | null
  updateSecuritySettings: (params: SecuritySettingsUpdate) => Promise<unknown>
  updateSecuritySettingsIsPending: boolean
  checkIpAllowlist: (
    params: IPAllowlistCheckRequest
  ) => Promise<IPAllowlistCheckResult>
  checkIpAllowlistIsPending: boolean
  /** Explains what the enforcement toggle restricts. */
  enforcementDescription: string
}

/**
 * Organization IP allowlist settings: enforcement toggle, named allowlists
 * managed through a create/edit dialog, and a saved-policy IP checker.
 */
export function OrgSettingsSecurityForm() {
  return (
    <IPAllowlistSettingsForm
      {...useOrgSecuritySettings()}
      enforcementDescription="Only allow sign-in and API access to this organization from the IP ranges in the allowlists below. Your current IP must be covered before enforcement can be enabled. Platform superusers are exempt."
    />
  )
}

/**
 * IP allowlist editor shared by organization and platform admin settings.
 */
export function IPAllowlistSettingsForm({
  securitySettings,
  securitySettingsIsLoading,
  securitySettingsError,
  updateSecuritySettings,
  updateSecuritySettingsIsPending,
  checkIpAllowlist,
  checkIpAllowlistIsPending,
  enforcementDescription,
}: IPAllowlistSettingsFormProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingIndex, setEditingIndex] = useState<number | null>(null)
  const [deletingIndex, setDeletingIndex] = useState<number | null>(null)
  const [checkIp, setCheckIp] = useState("")
  const [checkResult, setCheckResult] = useState<IPAllowlistCheckResult | null>(
    null
  )

  if (securitySettingsIsLoading) {
    return <CenteredSpinner />
  }
  if (securitySettingsError || !securitySettings) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading security settings: ${securitySettingsError?.message ?? "unknown error"}`}
      />
    )
  }

  const enabled = securitySettings.ip_allowlist_enabled
  const allowlists = securitySettings.ip_allowlists

  /** Persist the full policy; returns false when the API rejected it (toast already shown). */
  async function saveAllowlists(
    next: IPAllowlist[],
    nextEnabled = enabled
  ): Promise<boolean> {
    try {
      await updateSecuritySettings({
        ip_allowlist_enabled: nextEnabled,
        ip_allowlists: next,
      })
    } catch {
      return false
    }
    setCheckResult(null)
    return true
  }

  async function onToggleEnabled(checked: boolean) {
    await saveAllowlists(allowlists, checked)
  }

  async function onSaveAllowlist(values: AllowlistFormValues) {
    const entry: IPAllowlist = {
      name: values.name,
      description: values.description || null,
      cidrs: parseCidrLines(values.cidrs),
    }
    const next =
      editingIndex === null
        ? [...allowlists, entry]
        : allowlists.map((item, i) => (i === editingIndex ? entry : item))
    if (await saveAllowlists(next)) {
      setDialogOpen(false)
      setEditingIndex(null)
    }
  }

  async function onConfirmDelete() {
    if (deletingIndex === null) {
      return
    }
    await saveAllowlists(allowlists.filter((_, i) => i !== deletingIndex))
    setDeletingIndex(null)
  }

  function openCreate() {
    setEditingIndex(null)
    setDialogOpen(true)
  }

  function openEdit(index: number) {
    setEditingIndex(index)
    setDialogOpen(true)
  }

  async function onCheckIp() {
    if (!checkIp.trim()) {
      return
    }
    try {
      setCheckResult(await checkIpAllowlist({ ip_address: checkIp.trim() }))
    } catch {
      setCheckResult(null)
    }
  }

  const editing = editingIndex === null ? null : allowlists[editingIndex]
  const deleting = deletingIndex === null ? null : allowlists[deletingIndex]

  return (
    <>
      <SettingsSection title="IP allowlist">
        <SettingsCard>
          <SettingsRow
            label={
              <Label htmlFor="ip-allowlist-enabled">Enforce IP allowlist</Label>
            }
            description={enforcementDescription}
          >
            <Switch
              id="ip-allowlist-enabled"
              checked={enabled}
              disabled={updateSecuritySettingsIsPending}
              onCheckedChange={onToggleEnabled}
            />
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      <SettingsSection
        title="IP ranges"
        action={
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={openCreate}
            disabled={allowlists.length >= MAX_ALLOWLISTS}
          >
            <PlusIcon className="size-4" />
            Create IP allowlist
          </Button>
        }
      >
        <SettingsCard>
          {allowlists.length === 0 ? (
            <ListEmptyState
              className="!min-h-40"
              title="No IP allowlists"
              description="Add an allowlist to restrict access by IP address."
            />
          ) : (
            allowlists.map((item, index) => (
              <RowMenuTarget key={item.name}>
                <div>
                  <SettingsRow
                    label={item.name}
                    description={
                      <>
                        {item.description && (
                          <span className="block">{item.description}</span>
                        )}
                        <span className="block break-all font-mono">
                          {item.cidrs.join(", ")}
                        </span>
                      </>
                    }
                  >
                    <RowMenu>
                      <RowMenuButton />
                      <RowMenuContent>
                        <RowMenuItem onClick={() => openEdit(index)}>
                          <PencilIcon className="size-4" />
                          Edit
                        </RowMenuItem>
                        <RowMenuItem onClick={() => setDeletingIndex(index)}>
                          <Trash2Icon className="size-4" />
                          Delete
                        </RowMenuItem>
                      </RowMenuContent>
                    </RowMenu>
                  </SettingsRow>
                </div>
              </RowMenuTarget>
            ))
          )}
        </SettingsCard>
      </SettingsSection>

      <SettingsSection title="Validation">
        <SettingsCard>
          <SettingsRow
            label={
              <Label htmlFor="check-ip-address">Validate an IP address</Label>
            }
            description={
              checkResult ? (
                <IpCheckResult result={checkResult} />
              ) : (
                "Check an address against the saved allowlists."
              )
            }
          >
            <div className="flex items-center gap-2">
              <Input
                id="check-ip-address"
                value={checkIp}
                onChange={(e) => {
                  setCheckIp(e.target.value)
                  setCheckResult(null)
                }}
                placeholder="203.0.113.1"
                className="h-8 w-36 font-mono"
                autoComplete="off"
                spellCheck={false}
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={onCheckIp}
                disabled={checkIpAllowlistIsPending || !checkIp.trim()}
              >
                Check
              </Button>
            </div>
          </SettingsRow>
        </SettingsCard>
      </SettingsSection>

      {dialogOpen && (
        <AllowlistDialog
          open={dialogOpen}
          onOpenChange={(open) => {
            setDialogOpen(open)
            if (!open) {
              setEditingIndex(null)
            }
          }}
          initial={editing}
          existingNames={allowlists
            .filter((_, i) => i !== editingIndex)
            .map((item) => item.name.toLowerCase())}
          isPending={updateSecuritySettingsIsPending}
          onSubmit={onSaveAllowlist}
        />
      )}

      <AlertDialog
        open={deletingIndex !== null}
        onOpenChange={(open) => {
          if (!open) {
            setDeletingIndex(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete IP allowlist</AlertDialogTitle>
            <AlertDialogDescription>
              {deleting?.name} and its {deleting?.cidrs.length ?? 0} IP{" "}
              {deleting?.cidrs.length === 1 ? "range" : "ranges"} will be
              removed.
              {enabled && allowlists.length === 1
                ? " This is the last allowlist; enforcement will no longer restrict access."
                : ""}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              onClick={onConfirmDelete}
              disabled={updateSecuritySettingsIsPending}
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

interface AllowlistDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  initial: IPAllowlist | null
  existingNames: string[]
  isPending: boolean
  onSubmit: (values: AllowlistFormValues) => Promise<void>
}

function AllowlistDialog({
  open,
  onOpenChange,
  initial,
  existingNames,
  isPending,
  onSubmit,
}: AllowlistDialogProps) {
  const form = useForm<AllowlistFormValues>({
    resolver: zodResolver(
      allowlistFormSchema.refine(
        (values) => !existingNames.includes(values.name.toLowerCase()),
        {
          message: "An allowlist with this name already exists",
          path: ["name"],
        }
      )
    ),
    defaultValues: {
      name: initial?.name ?? "",
      description: initial?.description ?? "",
      cidrs: initial?.cidrs.join("\n") ?? "",
    },
  })

  const rangeCount = parseCidrLines(form.watch("cidrs")).length

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md" className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {initial ? "Edit IP allowlist" : "Create IP allowlist"}
          </DialogTitle>
          <DialogDescription>
            Name this allowlist and add the IP addresses or CIDR ranges it
            covers. A description helps you remember why each range exists.
          </DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form
            onSubmit={form.handleSubmit(onSubmit)}
            className="flex min-h-0 flex-1 flex-col"
            noValidate
          >
            <DialogBody>
              <FormField
                control={form.control}
                name="name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Name</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        placeholder="Corporate VPN"
                        autoComplete="off"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="description"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Description (optional)</FormLabel>
                    <FormControl>
                      <Input
                        {...field}
                        placeholder="Egress ranges for the office VPN, owned by IT"
                        autoComplete="off"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="cidrs"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>Allowed IP ranges</FormLabel>
                    <FormControl>
                      <Textarea
                        {...field}
                        rows={5}
                        placeholder={"203.0.113.0/24\n2001:db8::/32"}
                        className="font-mono"
                        autoComplete="off"
                        spellCheck={false}
                      />
                    </FormControl>
                    <FormDescription>
                      One IPv4 or IPv6 address or CIDR range per line.
                      {rangeCount > 0 &&
                        ` ${rangeCount} ${rangeCount === 1 ? "range" : "ranges"}.`}
                    </FormDescription>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </DialogBody>
            <DialogFooter>
              <Button size="sm" type="submit" disabled={isPending}>
                {initial ? "Save" : "Create IP allowlist"}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}

function IpCheckResult({ result }: { result: IPAllowlistCheckResult }) {
  if (!result.enforced) {
    return (
      <p className="flex items-center gap-2 text-muted-foreground">
        <CheckCircle2Icon className="size-4" />
        Allowed. The allowlist is not currently enforced.
      </p>
    )
  }
  if (result.allowed) {
    return (
      <p className="flex items-center gap-2 text-emerald-700">
        <CheckCircle2Icon className="size-4" />
        Allowed by {result.matched_cidr}
        {result.matched_allowlist ? ` (${result.matched_allowlist})` : ""}
      </p>
    )
  }
  return (
    <p className="flex items-center gap-2 text-destructive">
      <XCircleIcon className="size-4" />
      Not allowed by the current allowlists
    </p>
  )
}
