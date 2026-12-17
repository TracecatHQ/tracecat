"use client"

import { LayoutListIcon, type LucideIcon } from "lucide-react"
import type { ReactNode } from "react"
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { useFillRemainingHeight } from "@/hooks/use-fill-remaining-height"
import { cn } from "@/lib/utils"

/** Props for {@link ListEmptyState}. */
export interface ListEmptyStateProps {
  /** Icon for the kind of item the list holds. */
  icon?: LucideIcon
  title: ReactNode
  description?: ReactNode
  /** Actions shown under the description, such as a create button. */
  children?: ReactNode
  className?: string
}

/**
 * The empty state every list and table page shares: an icon tile, a title
 * and one line of description, centered in the space the rows would fill.
 */
export function ListEmptyState({
  icon: Icon = LayoutListIcon,
  title,
  description,
  children,
  className,
}: ListEmptyStateProps) {
  const { ref, minHeight } = useFillRemainingHeight<HTMLDivElement>()
  return (
    <div
      ref={ref}
      data-fill-page=""
      style={{ minHeight }}
      className={cn(
        "flex h-full min-h-64 w-full flex-1 items-center justify-center p-6",
        className
      )}
    >
      <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Icon className="size-5 text-muted-foreground/60" />
          </EmptyMedia>
          <EmptyTitle>{title}</EmptyTitle>
          {description ? (
            <EmptyDescription>{description}</EmptyDescription>
          ) : null}
        </EmptyHeader>
        {children ? <EmptyContent>{children}</EmptyContent> : null}
      </Empty>
    </div>
  )
}

/**
 * Splits a one-string empty message into the title and description of a
 * {@link ListEmptyState}: the first sentence, then the rest.
 */
export function splitEmptyMessage(message: string): {
  title: string
  description?: string
} {
  const end = message.indexOf(". ")
  if (end === -1) {
    return { title: message.replace(/\.$/, "") }
  }
  return {
    title: message.slice(0, end),
    description: message.slice(end + 2),
  }
}
