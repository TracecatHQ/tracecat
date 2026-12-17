"use client"

import { ArrowUpRightIcon, LockIcon } from "lucide-react"
import type { ReactNode } from "react"
import { Button } from "@/components/ui/button"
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

/** Props for {@link EntitlementRequiredEmptyState}. */
export interface EntitlementRequiredEmptyStateProps {
  /** Defaults to "Upgrade required". */
  title?: string
  /** One short sentence naming the feature the plan leaves out. */
  description: ReactNode
  /** Replaces the lock, for states that are not a plan block. */
  icon?: ReactNode
  className?: string
  /** Replaces the default "Learn more" link, such as with a reload button. */
  children?: ReactNode
}

/**
 * The state every page shows when the organization's plan leaves the feature
 * out: a lock tile, a title, one line naming the feature and a link to learn
 * more, centered in the page like a list's empty state.
 */
export function EntitlementRequiredEmptyState({
  title = "Upgrade required",
  description,
  icon,
  className,
  children,
}: EntitlementRequiredEmptyStateProps) {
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
            {icon ?? <LockIcon className="size-5 text-muted-foreground/60" />}
          </EmptyMedia>
          <EmptyTitle>{title}</EmptyTitle>
          <EmptyDescription>{description}</EmptyDescription>
        </EmptyHeader>
        <EmptyContent>
          {children ?? (
            <Button
              variant="outline"
              size="sm"
              className="h-7 bg-background text-xs"
              asChild
            >
              <a
                href="https://tracecat.com"
                target="_blank"
                rel="noopener noreferrer"
              >
                Learn more
                <ArrowUpRightIcon className="ml-1 size-3.5" />
              </a>
            </Button>
          )}
        </EmptyContent>
      </Empty>
    </div>
  )
}
