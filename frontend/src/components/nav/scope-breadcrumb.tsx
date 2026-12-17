"use client"

import { ChevronRightIcon } from "lucide-react"
import Link from "next/link"
import { Fragment, type ReactNode } from "react"
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb"
import { Skeleton } from "@/components/ui/skeleton"
import { useOrganization } from "@/hooks/use-organization"
import { useWorkspaceDetails } from "@/hooks/use-workspace"

/** One step of a {@link ScopeBreadcrumb}. */
export interface ScopeCrumb {
  label: string
  /** Omit for a step that is not a page of its own. */
  href?: string
}

/** The chevron between two steps of a top bar breadcrumb. */
export function CrumbSeparator() {
  return (
    <BreadcrumbSeparator className="shrink-0 text-muted-foreground/60 [&>svg]:size-3">
      <ChevronRightIcon />
    </BreadcrumbSeparator>
  )
}

/** Props for {@link ScopeBreadcrumb}. */
export interface ScopeBreadcrumbProps {
  /** Steps before `crumbs`: the organization, then the workspace or area. */
  scope: (string | undefined)[]
  /** Steps after the scope. The last one is the current page. */
  crumbs?: ScopeCrumb[]
  /**
   * A breadcrumb the page already renders (a folder path, an open case). It
   * follows the scope in place of `crumbs`.
   */
  children?: ReactNode
}

/**
 * The top bar's breadcrumb: where the page sits (organization, workspace)
 * in muted text, then the page and subpage.
 */
export function ScopeBreadcrumb({
  scope,
  crumbs = [],
  children,
}: ScopeBreadcrumbProps) {
  return (
    <div className="flex min-w-0 items-center gap-1.5 text-xs">
      <Breadcrumb className="min-w-0 max-md:hidden">
        <BreadcrumbList className="flex-nowrap gap-1.5 whitespace-nowrap text-xs sm:gap-1.5">
          {scope.map((label, index) => (
            <Fragment key={index}>
              <BreadcrumbItem className="min-w-0 text-muted-foreground">
                {label === undefined ? (
                  <Skeleton className="h-3.5 w-16" />
                ) : (
                  <span className="max-w-40 truncate">{label}</span>
                )}
              </BreadcrumbItem>
              <CrumbSeparator />
            </Fragment>
          ))}
        </BreadcrumbList>
      </Breadcrumb>
      {children ?? (
        <Breadcrumb className="min-w-0">
          <BreadcrumbList className="flex-nowrap gap-1.5 whitespace-nowrap text-xs sm:gap-1.5">
            {crumbs.map((crumb, index) => {
              const isLast = index === crumbs.length - 1
              let content: ReactNode = (
                <span className="font-medium">{crumb.label}</span>
              )
              if (isLast) {
                content = (
                  <BreadcrumbPage className="font-medium text-muted-foreground">
                    {crumb.label}
                  </BreadcrumbPage>
                )
              } else if (crumb.href) {
                content = (
                  <BreadcrumbLink
                    asChild
                    className="font-medium hover:no-underline"
                  >
                    <Link href={crumb.href}>{crumb.label}</Link>
                  </BreadcrumbLink>
                )
              }
              return (
                <Fragment key={`${crumb.label}:${crumb.href ?? ""}`}>
                  {index > 0 ? <CrumbSeparator /> : null}
                  <BreadcrumbItem>{content}</BreadcrumbItem>
                </Fragment>
              )
            })}
          </BreadcrumbList>
        </Breadcrumb>
      )}
    </div>
  )
}

/** The organization and workspace names that open a workspace page's breadcrumb. */
export function useWorkspaceBreadcrumbScope(): (string | undefined)[] {
  const { organization } = useOrganization()
  const { workspace } = useWorkspaceDetails()
  return [organization?.name, workspace?.name]
}
