import type { ComponentProps, ReactNode } from "react"
import { Checkbox } from "@/components/ui/checkbox"
import { cn } from "@/lib/utils"

/** Horizontal padding shared by a list's search and filter bands. */
export const PAGE_LIST_BAND_GUTTER_CLASS = "pl-3 pr-4"

/** Trailing padding shared by a list's rows and table viewport. */
export const PAGE_LIST_ROW_TRAILING_GUTTER_CLASS = "pr-4"

/** Horizontal padding shared by rows in full-width list viewports. */
export const PAGE_LIST_ROW_GUTTER_CLASS = "pl-[18px] pr-4"

/** Horizontal padding shared by selectable rows with a leading checkbox. */
export const PAGE_LIST_SELECTION_ROW_GUTTER_CLASS = "pl-3 pr-4"

/** Horizontal padding shared by rows in viewports with a vertical scrollbar. */
export const PAGE_LIST_SCROLL_ROW_GUTTER_CLASS = "pl-[18px] pr-4"

/** First- and last-column padding for shared data-table cells. */
export const PAGE_TABLE_CELL_GUTTER_CLASS = "first:pl-[18px] last:pr-0"

/** Extra trailing gutter for table action cells aligned with toolbar controls. */
export const PAGE_TABLE_ACTION_CELL_GUTTER_CLASS = "pr-1"

/** Leading padding for the first data column after a selection checkbox. */
export const PAGE_TABLE_FIRST_DATA_CELL_GUTTER_CLASS = "pl-[18px]"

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
      data-page-toolbar
      className={cn(
        "flex h-10 shrink-0 items-center gap-3 border-b",
        PAGE_LIST_BAND_GUTTER_CLASS,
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
  const hasSelectAll = Boolean(selection?.selectAll)

  return (
    <div
      data-page-filter-bar
      className={cn(
        "flex shrink-0 flex-wrap items-center gap-2 border-b py-2",
        PAGE_LIST_BAND_GUTTER_CLASS,
        className
      )}
    >
      {selection?.selectAll}
      <div
        className={cn("group/filter min-w-0 flex-1", !hasSelectAll && "pl-1.5")}
        data-has-selection={hasSelectAll}
      >
        {children}
      </div>
      {selection?.actions || trailing ? (
        <div className="ml-auto flex shrink-0 items-center gap-1.5">
          {selection?.actions}
          {trailing}
        </div>
      ) : null}
    </div>
  )
}

/** Props for {@link ListSelectionCheckbox}. */
export interface ListSelectionCheckboxProps
  extends ComponentProps<typeof Checkbox> {
  /** Hide the checkbox until its row (`group/item` or `group/row`) is hovered, focused, or checked. */
  showOnHover?: boolean
}

/** Aligns a list checkbox with the search icon and leaves room for row content. */
export function ListSelectionCheckbox({
  showOnHover = false,
  className,
  ...props
}: ListSelectionCheckboxProps) {
  const isSelected = props.checked === true || props.checked === "indeterminate"

  return (
    <span className="flex h-6 w-7 shrink-0 items-center justify-center">
      {props?.["aria-label"] && (
        <Checkbox
          {...props}
          className={cn(
            "border-muted-foreground/40 bg-transparent transition-colors",
            showOnHover &&
              !isSelected &&
              "opacity-0 group-hover/item:opacity-100 group-hover/row:opacity-100 focus-visible:opacity-100",
            className
          )}
        />
      )}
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
