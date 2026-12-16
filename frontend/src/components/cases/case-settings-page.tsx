"use client"

import { ArrowUpRight } from "lucide-react"
import type { ReactNode } from "react"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { TablePage } from "@/components/page-toolbar"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"

interface CaseSettingsEmptyStateProps {
  /** Icon shown above the title. */
  icon: ReactNode
  title: string
  description: string
}

/**
 * Empty state of a case configuration page: a centered message filling the
 * page, with no toolbar band since there is nothing to search.
 */
export function CaseSettingsEmptyState({
  icon,
  title,
  description,
}: CaseSettingsEmptyStateProps) {
  return (
    <TablePage>
      <div className="flex flex-1 items-center justify-center p-6">
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">{icon}</EmptyMedia>
            <EmptyTitle>{title}</EmptyTitle>
            <EmptyDescription>{description}</EmptyDescription>
          </EmptyHeader>
        </Empty>
      </div>
    </TablePage>
  )
}

/** Upgrade notice for a case configuration page that needs case add-ons. */
export function CaseSettingsEntitlementState({
  description,
}: {
  description: string
}) {
  return (
    <TablePage>
      <div className="flex flex-1 items-center justify-center p-6">
        <EntitlementRequiredEmptyState
          title="Enterprise only"
          description={description}
        >
          <Button
            variant="link"
            asChild
            className="text-muted-foreground"
            size="sm"
          >
            <a
              href="https://tracecat.com"
              target="_blank"
              rel="noopener noreferrer"
            >
              Learn more <ArrowUpRight className="size-4" />
            </a>
          </Button>
        </EntitlementRequiredEmptyState>
      </div>
    </TablePage>
  )
}
