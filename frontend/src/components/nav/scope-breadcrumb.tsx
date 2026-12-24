"use client"

import { ChevronRightIcon, ChevronsUpDownIcon, PinIcon } from "lucide-react"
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
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  useOrganization,
  useOrganizationMemberships,
} from "@/hooks/use-organization"
import { useUserDefaults } from "@/hooks/use-user-defaults"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import { useWorkspaceManager } from "@/lib/hooks"
import { switchOrganization } from "@/lib/organization-navigation"
import { cn } from "@/lib/utils"
import { getWorkspaceLandingPath } from "@/lib/workspace-navigation"
import { useWorkspaceId } from "@/providers/workspace-id"

/** One step of a {@link ScopeBreadcrumb}. */
export interface ScopeCrumb {
  label: string
  /** Omit for a step that is not a page of its own. */
  href?: string
}

/** A step in the scope prefix of {@link ScopeBreadcrumb}. */
export type ScopeBreadcrumbStep =
  | string
  | undefined
  | { kind: "organization"; label: string | undefined }
  | { kind: "workspace"; label: string | undefined }

/** Compute 1-2 character uppercase initials for an org or workspace badge. */
export function getScopeInitials(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean)
  if (words.length === 0) {
    return "?"
  }
  if (words.length === 1) {
    return words[0].substring(0, 2).toUpperCase()
  }
  return words
    .slice(0, 2)
    .map((word) => word[0])
    .join("")
    .toUpperCase()
}

/**
 * Compact default-pin control used inside org and workspace switcher rows.
 * Renders a muted `Default` pill when pinned and a hover-revealed pin icon
 * when unpinned; clicking or activating via keyboard toggles the default.
 */
export function PinDefaultButton({
  pinned,
  disabled,
  label,
  tooltip,
  onToggle,
}: {
  pinned: boolean
  disabled?: boolean
  label: string
  tooltip: string
  onToggle: () => void
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <DropdownMenuItem
          disabled={disabled}
          textValue=""
          aria-label={label}
          aria-pressed={pinned}
          onSelect={(event) => {
            event.preventDefault()
            onToggle()
          }}
          className={cn(
            "mr-2 flex shrink-0 cursor-pointer items-center justify-center rounded outline-none transition-opacity focus:text-foreground focus:opacity-100 data-[highlighted]:text-foreground data-[highlighted]:opacity-100 data-[disabled]:pointer-events-none data-[disabled]:opacity-40",
            pinned
              ? "px-0.5 text-[10px] font-medium text-muted-foreground opacity-100 hover:text-foreground"
              : "size-5 p-0 text-muted-foreground opacity-0 hover:bg-foreground/10 hover:text-foreground group-hover/item:opacity-100"
          )}
        >
          {pinned ? <span>Default</span> : <PinIcon className="size-3" />}
        </DropdownMenuItem>
      </TooltipTrigger>
      <TooltipContent side="right" className="text-xs">
        {tooltip}
      </TooltipContent>
    </Tooltip>
  )
}

function OrganizationScopeItem({ label }: { label: string | undefined }) {
  const { organization: activeOrganization } = useOrganization()
  const { organizations } = useOrganizationMemberships()
  const { defaultOrganizationId, setDefaultOrganization, isUpdating } =
    useUserDefaults()

  if (label === undefined) {
    return <Skeleton className="h-3.5 w-16" />
  }

  if (!organizations || organizations.length <= 1) {
    return <span className="max-w-40 truncate">{label}</span>
  }

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`Switch organization (${label})`}
          className="-mx-1 flex max-w-44 items-center gap-1.5 rounded-md px-2 py-1 text-muted-foreground outline-none transition-colors hover:bg-accent hover:text-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring data-[state=open]:bg-accent data-[state=open]:text-foreground"
        >
          <span className="truncate">{label}</span>
          <ChevronsUpDownIcon className="size-3 shrink-0 opacity-60" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        sideOffset={6}
        className="no-scrollbar flex max-h-[50vh] min-w-[230px] flex-col gap-0.5 overflow-y-auto rounded-lg p-1"
      >
        <DropdownMenuLabel className="px-2.5 py-1.5 text-xs font-medium text-muted-foreground">
          Organizations
        </DropdownMenuLabel>
        {organizations.map((org) => {
          const isActive = org.id === activeOrganization?.id
          const isPinned = org.id === defaultOrganizationId
          return (
            <div
              key={org.id}
              className={cn(
                "group/item flex items-center rounded-sm transition-colors hover:bg-accent focus-within:bg-accent",
                isActive && "bg-foreground/5 dark:bg-foreground/10"
              )}
            >
              <DropdownMenuItem
                className="flex min-w-0 flex-1 items-center gap-2 bg-transparent py-1.5 pl-2.5 pr-1.5 text-xs focus:bg-transparent"
                onSelect={() => {
                  if (!isActive) {
                    switchOrganization(org.id)
                  }
                }}
              >
                <span className="flex size-5 shrink-0 items-center justify-center rounded bg-muted text-[10px] font-medium text-muted-foreground">
                  {getScopeInitials(org.name)}
                </span>
                <span className="min-w-0 flex-1 truncate">{org.name}</span>
              </DropdownMenuItem>
              <PinDefaultButton
                pinned={isPinned}
                disabled={isUpdating}
                label={
                  isPinned
                    ? `Unpin ${org.name} as default organization`
                    : `Pin ${org.name} as default organization`
                }
                tooltip={
                  isPinned
                    ? "Default on sign-in (click to unpin)"
                    : "Pin as default organization"
                }
                onToggle={() => {
                  void setDefaultOrganization(
                    isPinned ? null : org.id,
                    activeOrganization?.id
                  )
                }}
              />
            </div>
          )
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function WorkspaceScopeItem({ label }: { label: string | undefined }) {
  const workspaceId = useWorkspaceId()
  const { workspaces } = useWorkspaceManager()
  const { organization: activeOrganization } = useOrganization()
  const { getPinnedWorkspaceId, setDefaultWorkspace, isUpdating } =
    useUserDefaults()

  if (label === undefined) {
    return <Skeleton className="h-3.5 w-16" />
  }

  if (!workspaces || workspaces.length <= 1) {
    return <span className="max-w-40 truncate">{label}</span>
  }

  const activeOrgId = activeOrganization?.id
  const pinnedWorkspaceId = getPinnedWorkspaceId(activeOrgId)

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`Switch workspace (${label})`}
          className="-mx-1 flex max-w-44 items-center gap-1.5 rounded-md px-2 py-1 text-muted-foreground outline-none transition-colors hover:bg-accent hover:text-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring data-[state=open]:bg-accent data-[state=open]:text-foreground"
        >
          <span className="truncate">{label}</span>
          <ChevronsUpDownIcon className="size-3 shrink-0 opacity-60" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        sideOffset={6}
        className="no-scrollbar flex max-h-[50vh] min-w-[230px] flex-col gap-0.5 overflow-y-auto rounded-lg p-1"
      >
        <DropdownMenuLabel className="px-2.5 py-1.5 text-xs font-medium text-muted-foreground">
          Workspaces
        </DropdownMenuLabel>
        {workspaces.map((workspace) => {
          const isActive = workspace.id === workspaceId
          const isPinned = workspace.id === pinnedWorkspaceId
          return (
            <div
              key={workspace.id}
              className={cn(
                "group/item flex items-center rounded-sm transition-colors hover:bg-accent focus-within:bg-accent",
                isActive && "bg-foreground/5 dark:bg-foreground/10"
              )}
            >
              <DropdownMenuItem asChild>
                <Link
                  href={getWorkspaceLandingPath(workspace.id)}
                  className="flex min-w-0 flex-1 items-center gap-2 bg-transparent py-1.5 pl-2.5 pr-1.5 text-xs focus:bg-transparent"
                >
                  <span className="flex size-5 shrink-0 items-center justify-center rounded bg-muted text-[10px] font-medium text-muted-foreground">
                    {getScopeInitials(workspace.name)}
                  </span>
                  <span className="min-w-0 flex-1 truncate">
                    {workspace.name}
                  </span>
                </Link>
              </DropdownMenuItem>
              {activeOrgId && (
                <PinDefaultButton
                  pinned={isPinned}
                  disabled={isUpdating}
                  label={
                    isPinned
                      ? `Unpin ${workspace.name} as default workspace`
                      : `Pin ${workspace.name} as default workspace`
                  }
                  tooltip={
                    isPinned
                      ? "Default workspace (click to unpin)"
                      : "Pin as default workspace"
                  }
                  onToggle={() => {
                    void setDefaultWorkspace(
                      activeOrgId,
                      isPinned ? null : workspace.id
                    )
                  }}
                />
              )}
            </div>
          )
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

function renderScopeStep(step: ScopeBreadcrumbStep): ReactNode {
  if (step === undefined) {
    return <Skeleton className="h-3.5 w-16" />
  }
  if (typeof step === "string") {
    return <span className="max-w-40 truncate">{step}</span>
  }
  if (step.kind === "organization") {
    return <OrganizationScopeItem label={step.label} />
  }
  return <WorkspaceScopeItem label={step.label} />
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
  scope: ScopeBreadcrumbStep[]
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
 * in muted text with quick-switch dropdowns when multiple options exist,
 * then the page and subpage.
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
          {scope.map((step, index) => (
            <Fragment key={index}>
              <BreadcrumbItem className="min-w-0 text-muted-foreground">
                {renderScopeStep(step)}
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

/** The organization and workspace steps that open a workspace page's breadcrumb. */
export function useWorkspaceBreadcrumbScope(): ScopeBreadcrumbStep[] {
  const { organization } = useOrganization()
  const { workspace } = useWorkspaceDetails()
  return [
    { kind: "organization", label: organization?.name },
    { kind: "workspace", label: workspace?.name },
  ]
}
