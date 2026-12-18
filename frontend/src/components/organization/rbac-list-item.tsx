"use client"

import { DotsHorizontalIcon } from "@radix-ui/react-icons"
import { ChevronRightIcon } from "lucide-react"
import type { ReactNode } from "react"
import { ListEmptyState } from "@/components/list-empty-state"
import {
  PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
  PageFilterBar,
  PageToolbar,
} from "@/components/page-toolbar"
import { Button } from "@/components/ui/button"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import { RowMenuTarget } from "@/components/ui/row-menu"
import { cn } from "@/lib/utils"

interface RbacListItemProps {
  title: ReactNode
  subtitle?: ReactNode
  badges?: ReactNode
  icon?: ReactNode
  actions?: ReactNode
  children?: ReactNode
  isExpanded?: boolean
  onExpandedChange?: (expanded: boolean) => void
  className?: string
  reserveExpandSpace?: boolean
  /** Counts and a short note at the end of the row, before the menu. */
  trailing?: ReactNode
}

/**
 * One row of an access list (roles, groups, members, MCP access): a chevron,
 * an icon, the title and its badges, then optional counts at the end. The row
 * expands in place to show its details.
 */
export function RbacListItem({
  title,
  subtitle,
  badges,
  icon,
  actions,
  children,
  isExpanded,
  onExpandedChange,
  className,
  reserveExpandSpace = true,
  trailing,
}: RbacListItemProps) {
  const hasExpandableContent = Boolean(children)

  return (
    <Collapsible open={isExpanded} onOpenChange={onExpandedChange}>
      <div
        className={cn(
          "group border-b border-border/50 last:border-b-0",
          className
        )}
      >
        <RowMenuTarget>
          <div
            className={cn(
              "flex items-center gap-3 px-3 py-2 transition-colors hover:bg-muted/50",
              PAGE_LIST_ROW_TRAILING_GUTTER_CLASS,
              isExpanded && "bg-muted/30"
            )}
          >
            {/* Expand chevron */}
            {hasExpandableContent ? (
              <CollapsibleTrigger asChild>
                <Button
                  variant="ghost"
                  size="sm"
                  className="size-7 shrink-0 p-0 hover:bg-transparent"
                >
                  <ChevronRightIcon
                    className={cn(
                      "size-4 text-muted-foreground transition-transform duration-200",
                      isExpanded && "rotate-90"
                    )}
                  />
                </Button>
              </CollapsibleTrigger>
            ) : reserveExpandSpace ? (
              <div className="size-7 shrink-0" />
            ) : null}

            {/* Icon */}
            {icon && (
              <div className="flex-shrink-0 text-muted-foreground">{icon}</div>
            )}

            {/* Main content - clickable to expand */}
            <CollapsibleTrigger asChild disabled={!hasExpandableContent}>
              <button
                type="button"
                className={cn(
                  "flex min-w-0 flex-1 items-center gap-3 text-left",
                  hasExpandableContent && "cursor-pointer"
                )}
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-xs font-medium">
                      {title}
                    </span>
                    {badges}
                  </div>
                  {subtitle && (
                    <div className="truncate text-xs text-muted-foreground">
                      {subtitle}
                    </div>
                  )}
                </div>
                {trailing ? (
                  <div className="flex shrink-0 items-center gap-2">
                    {trailing}
                  </div>
                ) : null}
              </button>
            </CollapsibleTrigger>

            {/* Actions */}
            {actions && (
              <div
                className="flex-shrink-0"
                onClick={(e) => e.stopPropagation()}
                onKeyDown={(e) => e.stopPropagation()}
              >
                {actions}
              </div>
            )}
          </div>
        </RowMenuTarget>

        {/* Expanded content */}
        {hasExpandableContent && (
          <CollapsibleContent>
            <div className="border-t border-border/30 py-3 pl-[52px] pr-4">
              {children}
            </div>
          </CollapsibleContent>
        )}
      </div>
    </Collapsible>
  )
}

/** Props for {@link RbacStatusBadge}. */
export interface RbacStatusBadgeProps {
  label: string
  /** `positive` shows a green dot; `muted` a grey one. */
  tone?: "positive" | "muted"
}

/** The small dot-and-label status badge of an access list row. */
export function RbacStatusBadge({
  label,
  tone = "muted",
}: RbacStatusBadgeProps) {
  return (
    <span
      className={cn(
        "inline-flex h-5 shrink-0 items-center gap-1.5 rounded-md bg-secondary px-1.5 text-[10px]",
        tone === "positive"
          ? "text-green-700 dark:text-green-400"
          : "text-muted-foreground"
      )}
    >
      <span
        className={cn(
          "size-1.5 shrink-0 rounded-full",
          tone === "positive" ? "bg-green-500" : "bg-muted-foreground"
        )}
      />
      {label}
    </span>
  )
}

/** Props for {@link RbacCountBadge}. */
export interface RbacCountBadgeProps {
  /** What is counted, used for the tooltip: "3 roles". */
  label: string
  count: number
  /** A `size-3` icon for the kind of thing counted. */
  children: ReactNode
}

/** An icon and a count, such as the number of roles a member holds. */
export function RbacCountBadge({
  label,
  count,
  children,
}: RbacCountBadgeProps) {
  return (
    <span
      title={`${count} ${label}`}
      className="inline-flex h-5 shrink-0 items-center gap-1 rounded-md bg-secondary px-1.5 text-[10px] text-secondary-foreground"
    >
      {children}
      {count}
    </span>
  )
}

interface RbacListContainerProps {
  children: ReactNode
  className?: string
}

export function RbacListContainer({
  children,
  className,
}: RbacListContainerProps) {
  return (
    <div className={cn("border-b border-border/50 bg-background", className)}>
      {children}
    </div>
  )
}

interface RbacListHeaderProps {
  /** A `ListHeaderSearch`, optionally followed by `h-6` filters. */
  left?: ReactNode
  /** Create actions, shown last. */
  right?: ReactNode
  /** Control that switches between the tables sharing this page. */
  viewSwitcher?: ReactNode
  /** `h-6` filter selects shown after the view switcher. */
  filters?: ReactNode
  className?: string
}

/**
 * The bands above an access list: search and create actions first, then the
 * view switcher and any filters, the same two rows list pages have.
 */
export function RbacListHeader({
  left,
  right,
  viewSwitcher,
  filters,
  className,
}: RbacListHeaderProps) {
  return (
    <>
      <PageToolbar className={className} actions={right}>
        {left}
      </PageToolbar>
      {viewSwitcher || filters ? (
        <PageFilterBar>
          {viewSwitcher}
          {filters}
        </PageFilterBar>
      ) : null}
    </>
  )
}

interface RbacListEmptyProps {
  message: string
  /** Line under the message. Defaults to a hint that fits the message. */
  description?: string
  className?: string
}

export function RbacListEmpty({
  message,
  description,
  className,
}: RbacListEmptyProps) {
  const fallback = message.includes("match")
    ? "Try a different search or clear your filters."
    : "Nothing has been added here yet."
  return (
    <ListEmptyState
      title={message}
      description={description ?? fallback}
      className={className}
    />
  )
}

interface RbacActionMenuProps {
  children: ReactNode
}

export function RbacActionMenu({ children }: RbacActionMenuProps) {
  return (
    <Button
      variant="ghost"
      className="size-7 p-0 opacity-0 transition-opacity group-hover:opacity-100 data-[state=open]:opacity-100"
    >
      <span className="sr-only">Open menu</span>
      <DotsHorizontalIcon className="size-4" />
    </Button>
  )
}

interface RbacDetailRowProps {
  label: string
  children: ReactNode
  className?: string
}

export function RbacDetailRow({
  label,
  children,
  className,
}: RbacDetailRowProps) {
  return (
    <div className={cn("flex items-start gap-2 text-xs", className)}>
      <span className="w-24 flex-shrink-0 font-medium text-muted-foreground">
        {label}
      </span>
      <div className="flex-1">{children}</div>
    </div>
  )
}

interface RbacBadgeProps {
  children: ReactNode
  variant?: "default" | "preset" | "custom"
  className?: string
}

export function RbacBadge({
  children,
  variant = "default",
  className,
}: RbacBadgeProps) {
  return (
    <span
      className={cn(
        "inline-flex h-5 shrink-0 items-center rounded-md px-1.5 text-[10px]",
        variant === "preset" && "bg-muted text-muted-foreground",
        variant === "custom" && "bg-primary/10 text-primary",
        variant === "default" && "bg-secondary text-secondary-foreground",
        className
      )}
    >
      {children}
    </span>
  )
}
