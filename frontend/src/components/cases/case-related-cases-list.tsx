"use client"

import { ExternalLink } from "lucide-react"
import {
  type MouseEvent,
  type ReactNode,
  useEffect,
  useRef,
  useState,
} from "react"
import type { CaseReadMinimal } from "@/client"
import { CaseBadge, CaseColumnBadge } from "@/components/cases/case-badge"
import {
  PRIORITIES,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import { Spinner } from "@/components/loading/spinner"
import { Button } from "@/components/ui/button"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { Skeleton } from "@/components/ui/skeleton"
import { useLinkedCases } from "@/hooks/use-linked-cases"
import { useMediaQuery } from "@/hooks/use-media-query"
import { getDisplayName } from "@/lib/auth"
import {
  formatCaseFieldDisplayLabel,
  isCustomFieldValueEmpty,
} from "@/lib/case-field-display"
import { caseHref } from "@/lib/cases/urls"
import { useGetCase } from "@/lib/hooks"

/** Props for {@link CaseRelatedCasesList}. */
export interface CaseRelatedCasesListProps {
  tableId: string
  rowId: string
  /** The case being viewed, left out of the list. */
  caseId: string
  workspaceId: string
}

const BADGE_CLASS = "h-5 shrink-0 px-1.5 py-0 text-[10px]"

/** Room for the 36rem profile drawer plus a 24rem card beside it. */
const CARD_BESIDE_QUERY = "(min-width: 62rem)"

function openCaseInNewTab(workspaceId: string, caseId: string): void {
  window.open(caseHref(workspaceId, caseId), "_blank", "noopener,noreferrer")
}

/**
 * Every other case that links a row, all pages loaded. Rows match the
 * Sub-cases panel's: ID, title, status and priority. Hovering one shows all of
 * its properties and custom fields in a fixed-height card that scrolls, and
 * clicking pins that card open.
 */
export function CaseRelatedCasesList({
  tableId,
  rowId,
  caseId,
  workspaceId,
}: CaseRelatedCasesListProps) {
  const {
    linkedCases,
    linkedCasesIsLoading,
    linkedCasesError,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  } = useLinkedCases({
    workspaceId,
    tableId,
    rowId,
    excludeCaseId: caseId,
  })
  // One card shows at a time: the hovered case's, else the pinned one's.
  const [hoveredCaseId, setHoveredCaseId] = useState<string | null>(null)
  const [pinnedCaseId, setPinnedCaseId] = useState<string | null>(null)
  // Below this width the drawer fills the viewport, so the card drops under
  // the row instead of opening off-screen.
  const cardSide = useMediaQuery(CARD_BESIDE_QUERY) ? "right" : "bottom"

  // The profile lists every related case, so keep paging until the last one.
  // A failed page leaves the error up instead of retrying in a loop.
  useEffect(() => {
    if (hasNextPage && !isFetchingNextPage && !linkedCasesError) {
      fetchNextPage()
    }
  }, [hasNextPage, isFetchingNextPage, linkedCasesError, fetchNextPage])

  // Leaving the window (e.g. for a case opened in a new tab) skips the row's
  // pointerleave, which would otherwise leave its card open.
  useEffect(() => {
    const clearHover = () => setHoveredCaseId(null)
    window.addEventListener("blur", clearHover)
    window.addEventListener("focus", clearHover)
    return () => {
      window.removeEventListener("blur", clearHover)
      window.removeEventListener("focus", clearHover)
    }
  }, [])

  let body: ReactNode
  if (linkedCasesIsLoading) {
    body = (
      <div className="space-y-1">
        {[...Array(3)].map((_, index) => (
          <Skeleton key={index} className="h-7 rounded-md" />
        ))}
      </div>
    )
  } else if (linkedCasesError) {
    body = (
      <p className="px-2 py-1.5 text-sm text-muted-foreground">
        Failed to load related cases.
      </p>
    )
  } else if (linkedCases.length === 0) {
    body = (
      <p className="px-2 py-1.5 text-sm text-muted-foreground">
        No other cases link this row.
      </p>
    )
  } else {
    body = (
      <div>
        {linkedCases.map((caseData) => (
          <RelatedCaseRow
            key={caseData.id}
            caseData={caseData}
            workspaceId={workspaceId}
            cardSide={cardSide}
            cardOpen={
              hoveredCaseId === caseData.id ||
              (hoveredCaseId === null && pinnedCaseId === caseData.id)
            }
            onHoverChange={(hovered) =>
              setHoveredCaseId((current) =>
                hovered ? caseData.id : current === caseData.id ? null : current
              )
            }
            onTogglePin={() =>
              setPinnedCaseId((current) =>
                current === caseData.id ? null : caseData.id
              )
            }
            onUnpin={() =>
              setPinnedCaseId((current) =>
                current === caseData.id ? null : current
              )
            }
          />
        ))}
        {hasNextPage && (
          <div className="flex h-9 items-center justify-center">
            <Spinner className="size-3" />
          </div>
        )}
      </div>
    )
  }

  return body
}

function RelatedCaseRow({
  caseData,
  workspaceId,
  cardSide,
  cardOpen,
  onHoverChange,
  onTogglePin,
  onUnpin,
}: {
  caseData: CaseReadMinimal
  workspaceId: string
  cardSide: "right" | "bottom"
  cardOpen: boolean
  onHoverChange: (hovered: boolean) => void
  onTogglePin: () => void
  onUnpin: () => void
}) {
  const triggerRef = useRef<HTMLButtonElement>(null)
  const status = STATUSES[caseData.status]
  const priority = PRIORITIES[caseData.priority]

  // Cmd/Ctrl-click and middle-click open the case instead of pinning its card.
  // The row gives up focus first: the browser restores it when the tab comes
  // back, and a focused trigger would reopen the card.
  function openInNewTab() {
    const focused = document.activeElement
    if (
      focused instanceof HTMLElement &&
      triggerRef.current?.contains(focused)
    ) {
      focused.blur()
    }
    onHoverChange(false)
    openCaseInNewTab(workspaceId, caseData.id)
  }

  function handleClickCapture(event: MouseEvent) {
    if (!event.metaKey && !event.ctrlKey) return
    event.preventDefault()
    event.stopPropagation()
    openInNewTab()
  }

  function handleAuxClick(event: MouseEvent) {
    if (event.button !== 1) return
    event.preventDefault()
    openInNewTab()
  }

  return (
    <HoverCard
      open={cardOpen}
      onOpenChange={onHoverChange}
      openDelay={300}
      closeDelay={100}
    >
      <HoverCardTrigger asChild>
        <button
          ref={triggerRef}
          type="button"
          className="flex h-9 w-full items-center gap-2 rounded-md px-2 text-left hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
          onClick={onTogglePin}
          onClickCapture={handleClickCapture}
          onAuxClick={handleAuxClick}
        >
          <span className="shrink-0 text-xs font-medium text-muted-foreground">
            {caseData.short_id}
          </span>
          <span className="min-w-0 flex-1 truncate text-sm">
            {caseData.summary}
          </span>
          {status && <CaseBadge {...status} className={BADGE_CLASS} />}
          {priority && <CaseBadge {...priority} className={BADGE_CLASS} />}
        </button>
      </HoverCardTrigger>
      <HoverCardContent
        side={cardSide}
        align="start"
        sideOffset={8}
        collisionPadding={8}
        // A pinned card whose row scrolls out of view hides until the row is
        // back, rather than hanging clipped at the drawer's edge.
        hideWhenDetached
        className="h-[min(24rem,var(--radix-hover-card-content-available-height,80vh))] w-[min(24rem,calc(100vw-1rem))] overflow-y-auto p-0"
        onPointerDownOutside={(event) => {
          // A click on this row toggles the pin itself, and modifier or
          // middle clicks only open a case in a new tab.
          const { originalEvent } = event.detail
          if (
            originalEvent.ctrlKey ||
            originalEvent.metaKey ||
            originalEvent.button === 1 ||
            (event.target instanceof Node &&
              triggerRef.current?.contains(event.target))
          ) {
            return
          }
          onUnpin()
        }}
        onEscapeKeyDown={onUnpin}
      >
        <CasePropertiesCard caseData={caseData} workspaceId={workspaceId} />
      </HoverCardContent>
    </HoverCard>
  )
}

function PropertyRow({
  label,
  children,
}: {
  label: string
  children: ReactNode
}) {
  return (
    <div className="grid grid-cols-[8rem_minmax(0,1fr)] items-center gap-2 py-1">
      <span className="truncate text-xs text-muted-foreground">{label}</span>
      <div className="flex min-w-0 flex-wrap items-center gap-1 text-xs">
        {children}
      </div>
    </div>
  )
}

function EmptyValue() {
  return <span className="text-muted-foreground">—</span>
}

function formatTimestamp(timestamp: string): string {
  const date = new Date(timestamp)
  return Number.isNaN(date.getTime()) ? timestamp : date.toLocaleString()
}

/**
 * A case's full property sheet for hover cards. The list row already holds the
 * core properties and dropdowns; custom fields come from the case itself,
 * fetched when the card first opens.
 */
export function CasePropertiesCard({
  caseData,
  workspaceId,
}: {
  caseData: CaseReadMinimal
  workspaceId: string
}) {
  const {
    caseData: detail,
    caseDataIsLoading,
    caseDataError,
  } = useGetCase({
    caseId: caseData.id,
    workspaceId,
  })
  const status = STATUSES[caseData.status]
  const priority = PRIORITIES[caseData.priority]
  const severity = SEVERITIES[caseData.severity]
  const caseTags = caseData.tags ?? []
  const customFields = detail?.fields.filter((field) => !field.reserved) ?? []

  return (
    <div className="flex flex-col">
      <div className="space-y-1 border-b px-4 py-3">
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs font-medium text-muted-foreground">
            {caseData.short_id}
          </span>
          <Button
            asChild
            variant="ghost"
            size="sm"
            className="h-6 gap-1 px-2 text-xs"
          >
            <a
              href={caseHref(workspaceId, caseData.id)}
              target="_blank"
              rel="noopener noreferrer"
            >
              Open case
              <ExternalLink className="size-3" />
            </a>
          </Button>
        </div>
        <p className="line-clamp-2 text-sm font-medium">{caseData.summary}</p>
      </div>
      <div className="px-4 py-2">
        <PropertyRow label="Status">
          {status ? (
            <CaseBadge {...status} className={BADGE_CLASS} />
          ) : (
            caseData.status
          )}
        </PropertyRow>
        <PropertyRow label="Priority">
          {priority ? (
            <CaseBadge {...priority} className={BADGE_CLASS} />
          ) : (
            caseData.priority
          )}
        </PropertyRow>
        <PropertyRow label="Severity">
          {severity ? (
            <CaseBadge {...severity} className={BADGE_CLASS} />
          ) : (
            caseData.severity
          )}
        </PropertyRow>
        <PropertyRow label="Assignee">
          {caseData.assignee ? (
            <span className="truncate">
              {getDisplayName(caseData.assignee)}
            </span>
          ) : (
            <EmptyValue />
          )}
        </PropertyRow>
        <PropertyRow label="Tags">
          {caseTags.length > 0 ? (
            caseTags.map((tag) => (
              <CaseColumnBadge
                key={tag.id}
                label={tag.name}
                color={tag.color}
                className={BADGE_CLASS}
              />
            ))
          ) : (
            <EmptyValue />
          )}
        </PropertyRow>
        <PropertyRow label="Tasks">
          <span className="tabular-nums">
            {caseData.num_tasks_completed}/{caseData.num_tasks_total}
          </span>
        </PropertyRow>
        <PropertyRow label="Created">
          {formatTimestamp(caseData.created_at)}
        </PropertyRow>
        <PropertyRow label="Updated">
          {formatTimestamp(caseData.updated_at)}
        </PropertyRow>
      </div>
      {caseData.dropdown_values.length > 0 && (
        <div className="border-t px-4 py-2">
          {caseData.dropdown_values.map((value) => (
            <PropertyRow
              key={value.definition_id}
              label={value.definition_name || value.definition_ref}
            >
              {value.option_label ? (
                <CaseColumnBadge
                  label={value.option_label}
                  iconName={value.option_icon_name}
                  color={value.option_color}
                  className={BADGE_CLASS}
                />
              ) : (
                <EmptyValue />
              )}
            </PropertyRow>
          ))}
        </div>
      )}
      <div className="border-t px-4 py-2">
        {caseDataIsLoading ? (
          <div className="space-y-2 py-1">
            <Skeleton className="h-4 rounded" />
            <Skeleton className="h-4 rounded" />
          </div>
        ) : caseDataError ? (
          <p className="py-1 text-xs text-muted-foreground">
            Failed to load custom fields.
          </p>
        ) : customFields.length === 0 ? (
          <p className="py-1 text-xs text-muted-foreground">
            No custom fields.
          </p>
        ) : (
          customFields.map((field) => (
            <PropertyRow key={field.id} label={field.display_name}>
              {isCustomFieldValueEmpty(field.value) ? (
                <EmptyValue />
              ) : (
                <span className="break-words">
                  {formatCaseFieldDisplayLabel(field.value, field.type)}
                </span>
              )}
            </PropertyRow>
          ))
        )}
      </div>
    </div>
  )
}
