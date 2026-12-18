"use client"

import { type FormEvent, useState } from "react"
import {
  SettingsCard,
  SettingsRow,
  SettingsSection,
} from "@/components/settings/settings-layout"
import { Button } from "@/components/ui/button"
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

function ChangePasswordForm() {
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
      setCurrentPassword("")
      setNewPassword("")
      setConfirmPassword("")
    } catch {
      // Toast is shown by the mutation.
    }
  }

  return (
    <SettingsSection title="Password">
      <form className="space-y-3" onSubmit={onSubmit}>
        <SettingsCard>
          <SettingsRow
            label={
              <Label htmlFor="change-password-current">Current password</Label>
            }
            description="Changing your password signs you out of other sessions."
          >
            <Input
              id="change-password-current"
              type="password"
              autoComplete="current-password"
              required
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
            />
          </SettingsRow>
          <SettingsRow
            label={<Label htmlFor="change-password-new">New password</Label>}
            description={
              tooShort ? (
                <span className="text-destructive">
                  Use at least {MIN_PASSWORD_LENGTH} characters.
                </span>
              ) : undefined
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
          </SettingsRow>
          <SettingsRow
            label={
              <Label htmlFor="change-password-confirm">
                Confirm new password
              </Label>
            }
            description={
              mismatch ? (
                <span className="text-destructive">
                  Passwords don&apos;t match.
                </span>
              ) : undefined
            }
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
          </SettingsRow>
        </SettingsCard>
        <div className="flex justify-end">
          <Button
            size="sm"
            type="submit"
            variant="outline"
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
        </div>
      </form>
    </SettingsSection>
  )
}
