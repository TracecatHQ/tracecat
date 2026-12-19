"use client"

import { type ReactNode, useRef } from "react"
import { ProviderIcon } from "@/components/icons"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  type DialogPanelSize,
  DialogTitle,
} from "@/components/ui/dialog"

/**
 * The Channels page's dialog: managing a bot and adding one both open here.
 * Mounted only while open; `onClose` unmounts it.
 */
export function ChannelsSideSheet({
  label,
  providerId,
  title,
  badge,
  size = "md",
  onClose,
  closeDisabled = false,
  footer,
  children,
}: {
  /** One line under the title saying what the dialog is for. */
  label: string
  providerId: string
  title: string
  badge?: ReactNode
  size?: DialogPanelSize
  onClose: () => void
  /** A request is running; closing would drop its callbacks. */
  closeDisabled?: boolean
  /** Actions pinned under the body. */
  footer?: ReactNode
  children: ReactNode
}) {
  const contentRef = useRef<HTMLDivElement>(null)
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !closeDisabled) {
          onClose()
        }
      }}
    >
      <DialogContent
        ref={contentRef}
        size={size}
        className="focus:outline-none"
        // Focus the panel, not its first control: a help button there would
        // open its tooltip over the form.
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          contentRef.current?.focus()
        }}
      >
        <DialogHeader>
          <div className="flex min-w-0 items-center gap-2">
            <ProviderIcon
              providerId={providerId}
              className="size-[18px] shrink-0 p-0"
            />
            <DialogTitle className="truncate">{title}</DialogTitle>
            {badge}
          </div>
          <DialogDescription>{label}</DialogDescription>
        </DialogHeader>
        <DialogBody>{children}</DialogBody>
        {footer ? <DialogFooter>{footer}</DialogFooter> : null}
      </DialogContent>
    </Dialog>
  )
}
