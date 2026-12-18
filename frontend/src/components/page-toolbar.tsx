import type { ComponentProps, ReactNode } from "react"
import { Checkbox } from "@/components/ui/checkbox"
import { cn } from "@/lib/utils"

/** Props for {@link PageToolbar}. */
export interface PageToolbarProps {
  /** Left side: a `ListHeaderSearch`, or a muted count when there is no search. */
  children?: ReactNode
  /** Right side: counts, pagination, view options, then create actions. */
  actions?: ReactNode
  className?: string
}

/**
 * The first band of a list or table page: search on the left, the page's
 * controls and create actions on the right. It replaces the page header, so
 * it carries no title; the sidebar panel names the page.
 */
export function PageToolbar({
  children,
  actions,
  className,
}: PageToolbarProps) {
  return (
    <header
      className={cn(
        "flex h-10 shrink-0 items-center gap-3 border-b pl-3 pr-4",
        className
      )}
    >
      {children ?? <div className="flex-1" />}
      {actions ? (
        <div className="ml-auto flex shrink-0 items-center gap-2">
          {actions}
        </div>
      ) : null}
    </header>
  )
}

/** Props for {@link PageFilterBar}. */
export interface PageFilterBarProps {
  children: ReactNode
  selection?: { selectAll: ReactNode; actions?: ReactNode }
  /** Right-aligned controls such as sort or a page-size select. */
  trailing?: ReactNode
  className?: string
}

/**
 * The optional second band under a {@link PageToolbar}: `h-6` filter selects
 * or chips on the left, sort and limit controls on the right.
 */
export function PageFilterBar({
  children,
  selection,
  trailing,
  className,
}: PageFilterBarProps) {
  return (
    <div
      className={cn(
        "flex shrink-0 flex-wrap items-center gap-2 border-b py-2 pl-3 pr-4",
        className
      )}
    >
      {selection?.selectAll}
      {children}
      {selection?.actions || trailing ? (
        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          {selection?.actions}
          {trailing}
        </div>
      ) : null}
    </div>
  )
}

/** Aligns a list checkbox with the search icon and leaves room for row content. */
export function ListSelectionCheckbox(props: ComponentProps<typeof Checkbox>) {
  return (
    <span className="flex h-6 w-7 shrink-0 items-center justify-center">
      {props?.["aria-label"] && <Checkbox {...props} />}
    </span>
  )
}

/** Props for {@link TablePage}. */
export interface TablePageProps {
  children: ReactNode
  className?: string
}

/**
 * A tabular page: full width, no title or description, bands stacked edge to
 * edge. Put a {@link PageToolbar} first, then the table.
 */
export function TablePage({ children, className }: TablePageProps) {
  return (
    <div className="size-full overflow-auto">
      <div className={cn("flex min-h-full w-full flex-col", className)}>
        {children}
      </div>
    </div>
  )
}
