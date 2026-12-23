"use client"

import { KeyRound, Trash2 } from "lucide-react"
import { useState } from "react"
import { RecoveryCodes } from "@/components/auth/recovery-codes"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { SignInCredentials } from "@/components/settings/sign-in-credentials"
import { Badge } from "@/components/ui/badge"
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
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { toast } from "@/components/ui/use-toast"
import { useSecurityKeys } from "@/hooks/use-mfa"
import { getApiErrorDetail } from "@/lib/errors"
import { useQuery } from "@/lib/query"
import {
  getMfaStatus,
  MFA_STATUS_QUERY_KEY,
  registerSecurityKey,
} from "@/lib/webauthn"

function formatDate(value: string | null) {
  return value ? new Date(value).toLocaleDateString() : "Never"
}

/** Security keys, recovery codes, and sign-in credentials. */
export function SecuritySettings({ platform = false }: { platform?: boolean }) {
  const { data: status } = useQuery({
    queryKey: MFA_STATUS_QUERY_KEY,
    queryFn: getMfaStatus,
  })
  const {
    credentials,
    isLoading,
    refresh,
    deleteCredential,
    deletePending,
    regenerateRecoveryCodes,
    regeneratePending,
  } = useSecurityKeys()
  const [name, setName] = useState("")
  const [registering, setRegistering] = useState(false)
  const [addOpen, setAddOpen] = useState(false)
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null)

  const addKey = async () => {
    setRegistering(true)
    try {
      const result = await registerSecurityKey(name.trim() || "Security key")
      setName("")
      setAddOpen(false)
      if (result.recovery_codes?.length) {
        setRecoveryCodes(result.recovery_codes)
      }
      await refresh()
      toast({ title: "Security key added" })
    } catch (error) {
      toast({
        title: "Failed to add security key",
        description:
          getApiErrorDetail(error) ??
          (error instanceof Error ? error.message : "Please try again."),
        variant: "destructive",
      })
    } finally {
      setRegistering(false)
    }
  }

  if (isLoading) {
    return <CenteredSpinner />
  }

  const hasKeys = (credentials?.length ?? 0) > 0
  return (
    <div className="space-y-8">
      <SignInCredentials />
      <Dialog
        open={addOpen}
        onOpenChange={(open) => {
          if (!open && registering) return
          setAddOpen(open)
        }}
      >
        <DialogContent size="sm" className="max-w-sm">
          <DialogHeader>
            <DialogTitle>Add security key</DialogTitle>
            <DialogDescription>
              Name the key, then follow your browser&apos;s prompt.
            </DialogDescription>
          </DialogHeader>
          <form
            className="flex min-h-0 flex-1 flex-col"
            onSubmit={(event) => {
              event.preventDefault()
              void addKey()
            }}
          >
            <DialogBody>
              <div className="space-y-1.5">
                <Label htmlFor="new-security-key-name" className="text-xs">
                  Key name
                </Label>
                <Input
                  id="new-security-key-name"
                  placeholder="Security key"
                  value={name}
                  maxLength={100}
                  disabled={registering}
                  onChange={(e) => setName(e.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  Shown in your list of keys, so you can tell them apart.
                </p>
              </div>
            </DialogBody>
            <DialogFooter>
              <Button size="sm" type="submit" disabled={registering}>
                {registering ? "Waiting for key..." : "Add security key"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      <SettingsSection title="Security keys and passkeys">
        <SettingsCard>
          <SettingsRow
            label="Add a security key or passkey"
            description={
              <>
                {platform
                  ? "Verify privileged admin actions with a security key or passkey."
                  : "Use a security key or passkey at sign-in."}
                {status?.required_by_policy &&
                  " Your organization requires at least one."}
                {status && !status.webauthn_available && (
                  <span className="mt-1 block text-destructive">
                    Security keys are unavailable.
                  </span>
                )}
              </>
            }
          >
            <Button
              variant="outline"
              size="sm"
              onClick={() => setAddOpen(true)}
              disabled={registering || status?.webauthn_available === false}
            >
              Add security key
            </Button>
          </SettingsRow>
          {hasKeys ? (
            credentials?.map((credential) => (
              <SettingsRow
                key={credential.id}
                label={
                  <span className="flex items-center gap-2">
                    <KeyRound className="size-4 shrink-0 text-muted-foreground" />
                    <span className="truncate">{credential.name}</span>
                    <Badge variant="secondary">
                      {credential.backup_eligible
                        ? "Synced passkey"
                        : "Security key"}
                    </Badge>
                  </span>
                }
                description={`Added ${formatDate(credential.created_at)} · Last used ${formatDate(credential.last_used_at)}`}
              >
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label={`Remove ${credential.name}`}
                  disabled={deletePending}
                  onClick={() =>
                    void deleteCredential(credential.id).catch(() => undefined)
                  }
                >
                  <Trash2 className="size-4" />
                </Button>
              </SettingsRow>
            ))
          ) : (
            <ListEmptyState
              className="!min-h-40"
              icon={KeyRound}
              title="No security keys"
              description="Add a security key or passkey to verify your sign-ins."
            />
          )}
        </SettingsCard>
      </SettingsSection>

      {hasKeys && (
        <SettingsSection title="Recovery codes">
          <SettingsCard>
            <SettingsRow
              label="Generate recovery codes"
              description={`${status?.recovery_codes_remaining ?? 0} unused. Generating new codes invalidates the old ones.`}
            >
              <Button
                size="sm"
                variant="outline"
                disabled={regeneratePending}
                onClick={async () => {
                  try {
                    setRecoveryCodes(await regenerateRecoveryCodes())
                  } catch {
                    // Toast is shown by the mutation.
                  }
                }}
              >
                Generate new recovery codes
              </Button>
            </SettingsRow>
          </SettingsCard>
          {recoveryCodes && <RecoveryCodes codes={recoveryCodes} />}
        </SettingsSection>
      )}
    </div>
  )
}
