"use client"

import type { ButtonHTMLAttributes, ReactNode } from "react"
import {
  CASE_PANEL_EMPTY_ACTION_BUTTON_CLASS,
  CASE_PANEL_EMPTY_ACTION_CLASS,
} from "@/components/cases/case-task-fields"
import { cn } from "@/lib/utils"

/** Props for {@link CasePanelEmptyAction}. */
export interface CasePanelEmptyActionProps
  extends ButtonHTMLAttributes<HTMLButtonElement> {
  /** 16px glyph shown in the leading 24px slot. */
  icon: ReactNode
  children: ReactNode
}

/**
 * A case panel's empty state as one pressable box: Tasks, Attachments,
 * Sub-cases and Tables all render this when they have nothing listed, so the
 * four empty panels share one height, inset and press state.
 */
export function CasePanelEmptyAction({
  icon,
  children,
  className,
  type = "button",
  ...props
}: CasePanelEmptyActionProps) {
  return (
    <button
      type={type}
      className={cn(
        CASE_PANEL_EMPTY_ACTION_CLASS,
        CASE_PANEL_EMPTY_ACTION_BUTTON_CLASS,
        className
      )}
      {...props}
    >
      <span className="flex size-6 shrink-0 items-center justify-center">
        {icon}
      </span>
      {children}
    </button>
  )
}

/** Read-only counterpart of {@link CasePanelEmptyAction}, for viewers without the scope to act. */
export function CasePanelEmptyNote({ children }: { children: ReactNode }) {
  return (
    <p className={cn(CASE_PANEL_EMPTY_ACTION_CLASS, "font-normal")}>
      {children}
    </p>
  )
}
