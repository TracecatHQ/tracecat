"use client"

import Link from "next/link"
import { useState } from "react"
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

const STORAGE_KEY = "tracecat:platform-registry-break-glass-ack"

/** Props for {@link PlatformRegistryBreakGlassNotice}. */
export interface PlatformRegistryBreakGlassNoticeProps {
  /** Destination route in Custom registry for the redirect button. */
  customRegistryHref: string
}

/**
 * Entry dialog warning superusers that Platform Registry pages are for
 * break-glass / restore actions only, pointing day-to-day users to Custom registry.
 */
export function PlatformRegistryBreakGlassNotice({
  customRegistryHref,
}: PlatformRegistryBreakGlassNoticeProps) {
  const [open, setOpen] = useState(() => {
    if (typeof window === "undefined") return true
    try {
      return window.sessionStorage.getItem(STORAGE_KEY) !== "1"
    } catch {
      return true
    }
  })

  const handleContinue = () => {
    try {
      window.sessionStorage.setItem(STORAGE_KEY, "1")
    } catch {
      // Ignore storage failures in restricted browsing contexts.
    }
    setOpen(false)
  }

  return (
    <AlertDialog open={open} onOpenChange={setOpen}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Break-glass registry controls</AlertDialogTitle>
          <AlertDialogDescription>
            Platform registry management is for break-glass and restore actions
            only, not day-to-day use. Changes here can cause unintended
            consequences such as a broken registry or missing registries across
            workspaces. Use Custom registry instead to manage your own actions.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <Button variant="outline" size="sm" asChild>
            <Link href={customRegistryHref}>Go to Custom registry</Link>
          </Button>
          <AlertDialogAction onClick={handleContinue}>
            Continue anyway
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

/** Props for {@link PlatformRegistryActionConfirmDialog}. */
export interface PlatformRegistryActionConfirmDialogProps {
  /** Whether the dialog is open. */
  open: boolean
  /** Callback when open state changes. */
  onOpenChange: (open: boolean) => void
  /** Dialog title. */
  title: string
  /** Concise action-specific warning sentence. */
  description: string
  /** Label for the confirm button. */
  confirmLabel: string
  /** Whether the confirm button uses destructive styling. */
  destructive?: boolean
  /** Destination route in Custom registry. */
  customRegistryHref: string
  /** Called when the user confirms the break-glass action. */
  onConfirm: () => void
}

/** Confirmation dialog for mutating Platform Registry actions. */
export function PlatformRegistryActionConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  destructive = false,
  customRegistryHref,
  onConfirm,
}: PlatformRegistryActionConfirmDialogProps) {
  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
          <AlertDialogDescription className="space-y-2">
            <span className="block">{description}</span>
            <span className="block">
              This is a break-glass action and can cause a broken or missing
              registry. For day-to-day changes, use{" "}
              <Link
                href={customRegistryHref}
                className="underline underline-offset-4 hover:text-foreground"
              >
                Custom registry
              </Link>{" "}
              instead.
            </span>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction
            onClick={onConfirm}
            className={
              destructive
                ? "bg-destructive text-destructive-foreground hover:bg-destructive/90"
                : undefined
            }
          >
            {confirmLabel}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
