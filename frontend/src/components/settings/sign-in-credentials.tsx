"use client"

import { type FormEvent, type ReactNode, useState } from "react"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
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
import { useSignInCredentials } from "@/hooks/use-sign-in-credentials"

// The sign-in form rejects shorter passwords, so don't let users save one.
const MIN_PASSWORD_LENGTH = 12

/** Password change form for users who sign in with a password. */
export function SignInCredentials() {
  const { canChangeCredentials, isLoading } = useSignInCredentials()
  if (isLoading || !canChangeCredentials) {
    return null
  }
  return <ChangePasswordForm />
}

const CHANGE_PASSWORD_FORM_ID = "change-password-form"

function ChangePasswordForm() {
  const [open, setOpen] = useState(false)
  return (
    <SettingsSection title="Password">
      <SettingsCard>
        <SettingsRow
          label="Password"
          description="Changing your password signs you out of other sessions."
        >
          <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
            Change password
          </Button>
        </SettingsRow>
      </SettingsCard>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent size="md" className="max-w-sm">
          <DialogHeader>
            <DialogTitle>Change password</DialogTitle>
            <DialogDescription>
              This signs you out of other sessions.
            </DialogDescription>
          </DialogHeader>
          {open ? <ChangePasswordFields onDone={() => setOpen(false)} /> : null}
        </DialogContent>
      </Dialog>
    </SettingsSection>
  )
}

function PasswordField({
  id,
  label,
  error,
  children,
}: {
  id: string
  label: string
  error?: string
  children: ReactNode
}) {
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id} className="text-xs">
        {label}
      </Label>
      {children}
      {error ? <p className="text-xs text-destructive">{error}</p> : null}
    </div>
  )
}

function ChangePasswordFields({ onDone }: { onDone: () => void }) {
  const { changePassword, changePasswordPending } = useSignInCredentials()
  const [currentPassword, setCurrentPassword] = useState("")
  const [newPassword, setNewPassword] = useState("")
  const [confirmPassword, setConfirmPassword] = useState("")
  const mismatch = confirmPassword.length > 0 && newPassword !== confirmPassword
  const tooShort =
    newPassword.length > 0 && newPassword.length < MIN_PASSWORD_LENGTH

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (newPassword !== confirmPassword || tooShort) {
      return
    }
    try {
      await changePassword({
        current_password: currentPassword,
        new_password: newPassword,
      })
      onDone()
    } catch {
      // Toast is shown by the mutation.
    }
  }

  return (
    <form
      id={CHANGE_PASSWORD_FORM_ID}
      className="flex min-h-0 flex-1 flex-col"
      onSubmit={onSubmit}
    >
      <DialogBody>
        <PasswordField id="change-password-current" label="Current password">
          <Input
            id="change-password-current"
            type="password"
            autoComplete="current-password"
            required
            value={currentPassword}
            onChange={(e) => setCurrentPassword(e.target.value)}
          />
        </PasswordField>
        <PasswordField
          id="change-password-new"
          label="New password"
          error={
            tooShort
              ? `Use at least ${MIN_PASSWORD_LENGTH} characters.`
              : undefined
          }
        >
          <Input
            id="change-password-new"
            type="password"
            autoComplete="new-password"
            required
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
          />
        </PasswordField>
        <PasswordField
          id="change-password-confirm"
          label="Confirm new password"
          error={mismatch ? "Passwords don't match." : undefined}
        >
          <Input
            id="change-password-confirm"
            type="password"
            autoComplete="new-password"
            required
            aria-invalid={mismatch}
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
          />
        </PasswordField>
      </DialogBody>
      <DialogFooter>
        <Button
          size="sm"
          type="submit"
          disabled={
            changePasswordPending ||
            !currentPassword ||
            !newPassword ||
            tooShort ||
            newPassword !== confirmPassword
          }
        >
          {changePasswordPending ? "Updating..." : "Change password"}
        </Button>
      </DialogFooter>
    </form>
  )
}
