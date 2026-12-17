import type { ReactNode } from "react"
import { cn } from "@/lib/utils"

/** Row layout shared by {@link SettingsRow} and form items inside a {@link SettingsCard}. */
export const SETTINGS_ROW_CLASS_NAME =
  "flex flex-row items-center justify-between gap-6 space-y-0 px-4 py-3"

/** Props for {@link SettingsPage}. */
export interface SettingsPageProps {
  /** Names the page for callers; the top bar's breadcrumb displays it. */
  title: string
  description?: ReactNode
  /** Controls shown at the right of the description, such as a create button. */
  actions?: ReactNode
  /** `wide` is for pages whose main content is a table. */
  width?: "default" | "wide"
  children: ReactNode
}

/**
 * A settings page: a centered column of stacked sections. The page title is
 * not repeated here because the top bar's breadcrumb already shows it.
 */
export function SettingsPage({
  description,
  actions,
  width = "default",
  children,
}: SettingsPageProps) {
  return (
    <div className="size-full overflow-auto">
      <div
        className={cn(
          "mx-auto flex w-full flex-col gap-8 px-6 py-8 has-[>[data-fill-page]:only-child]:max-w-none has-[>[data-fill-page]:only-child]:p-0",
          width === "wide" ? "max-w-[1000px]" : "max-w-[720px]"
        )}
      >
        {description || actions ? (
          <div className="flex w-full items-center justify-between gap-4 px-1">
            <p className="min-w-0 text-sm text-muted-foreground">
              {description}
            </p>
            {actions ? <div className="shrink-0">{actions}</div> : null}
          </div>
        ) : null}
        {children}
      </div>
    </div>
  )
}

/** Props for {@link SettingsSection}. */
export interface SettingsSectionProps {
  title?: string
  description?: ReactNode
  /** Control shown at the right of the section heading. */
  action?: ReactNode
  className?: string
  children: ReactNode
}

/** A titled group of settings inside a {@link SettingsPage}. */
export function SettingsSection({
  title,
  description,
  action,
  className,
  children,
}: SettingsSectionProps) {
  return (
    <section className={cn("space-y-3", className)}>
      {title || action ? (
        <div className="flex items-end justify-between gap-4 px-1">
          <div className="min-w-0 space-y-1">
            {title ? <h3 className="text-sm font-medium">{title}</h3> : null}
            {description ? (
              <p className="text-xs text-muted-foreground">{description}</p>
            ) : null}
          </div>
          {action ? <div className="shrink-0">{action}</div> : null}
        </div>
      ) : null}
      {children}
    </section>
  )
}

/** Props for {@link SettingsCard}. */
export interface SettingsCardProps {
  /** `destructive` outlines the card for irreversible actions. */
  variant?: "default" | "destructive"
  className?: string
  children: ReactNode
}

/** A bordered list of setting rows separated by dividers. */
export function SettingsCard({
  variant = "default",
  className,
  children,
}: SettingsCardProps) {
  return (
    <div
      className={cn(
        "divide-y divide-border/60 rounded-lg border bg-muted/20",
        variant === "destructive" && "border-destructive/50",
        className
      )}
    >
      {children}
    </div>
  )
}

/** Props for {@link SettingsRow}. */
export interface SettingsRowProps {
  label: ReactNode
  description?: ReactNode
  /** The control for this setting, aligned to the right. */
  children?: ReactNode
  className?: string
}

/** One setting in a {@link SettingsCard}: label and description, then a control. */
export function SettingsRow({
  label,
  description,
  children,
  className,
}: SettingsRowProps) {
  return (
    <div className={cn(SETTINGS_ROW_CLASS_NAME, className)}>
      <div className="min-w-0 space-y-0.5">
        <div className="text-sm font-medium">{label}</div>
        {description ? (
          <div className="text-xs text-muted-foreground">{description}</div>
        ) : null}
      </div>
      {children ? <div className="shrink-0">{children}</div> : null}
    </div>
  )
}
