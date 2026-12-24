"use client"

import {
  LayersPlusIcon,
  LinkIcon,
  PencilIcon,
  PinIcon,
  PinOffIcon,
  StarIcon,
  StarOffIcon,
  Trash2Icon,
} from "lucide-react"
import type { ReactNode } from "react"
import { CommandItem } from "@/components/ui/command"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuSeparator,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { cn } from "@/lib/utils"

/** Minimal shape shared by Case, Run, and Session views for menu rendering. */
export interface ViewMenuItemData {
  id: string
  name: string
  kind: "builtin" | "custom"
  visibility: "personal" | "workspace"
  can_edit?: boolean
  pinned?: boolean
}

interface ViewMenuItemRowProps {
  item: ViewMenuItemData
  isActive: boolean
  isDefault: boolean
  canUpdateWorkspace: boolean
  isUpdatingDefault?: boolean
  duplicateBlockedReason?: string | null
  onSelect: () => void
  onEdit?: () => void
  onDuplicate?: () => void
  onTogglePin: () => void
  onCopyLink: () => void
  onSetDefault: () => void
  onRemoveDefault: () => void
  onDelete?: () => void
}

/**
 * Shared view switcher row for Cases, Runs, and Sessions.
 *
 * Renders the check mark, name, optional Default badge, hover-revealed pin and
 * `...` overflow menu button, and wraps the entire row in `RowMenuTarget` so
 * right-clicking anywhere on the row (including the view name) opens the exact
 * same action menu as the `...` button.
 */
export function ViewMenuItemRow({
  item,
  isActive,
  isDefault,
  canUpdateWorkspace,
  isUpdatingDefault = false,
  duplicateBlockedReason = null,
  onSelect,
  onEdit,
  onDuplicate,
  onTogglePin,
  onCopyLink,
  onSetDefault,
  onRemoveDefault,
  onDelete,
}: ViewMenuItemRowProps) {
  const isCustom = item.kind === "custom"
  const canBeDefault =
    item.kind === "builtin" || item.visibility === "workspace"

  let defaultMenuItem: ReactNode = null
  if (canUpdateWorkspace) {
    if (isDefault) {
      defaultMenuItem = (
        <RowMenuItem
          disabled={isUpdatingDefault}
          onSelect={onRemoveDefault}
          className="gap-2 text-xs"
        >
          <StarOffIcon className="size-3.5" />
          Remove as default
        </RowMenuItem>
      )
    } else {
      defaultMenuItem = (
        <RowMenuItem
          disabled={isUpdatingDefault || !canBeDefault}
          title={
            canBeDefault ? undefined : "Share with workspace to set as default"
          }
          onSelect={onSetDefault}
          className="gap-2 text-xs"
        >
          <StarIcon className="size-3.5" />
          Set as default
        </RowMenuItem>
      )
    }
  }

  return (
    <RowMenuTarget>
      <CommandItem
        value={`${item.name} ${item.id}`}
        onSelect={onSelect}
        data-view-actions=""
        className={cn(
          "group flex items-center gap-0 text-xs",
          isActive && "bg-foreground/5 dark:bg-foreground/10"
        )}
      >
        <span className="min-w-0 flex-1 truncate">{item.name}</span>
        {isDefault && (
          <span className="ml-1.5 shrink-0 text-[10px] font-medium text-muted-foreground">
            Default
          </span>
        )}
        <button
          type="button"
          aria-label={item.pinned ? "Unpin from sidebar" : "Pin to sidebar"}
          title={item.pinned ? "Unpin from sidebar" : "Pin to sidebar"}
          className="flex h-5 w-0 shrink-0 items-center justify-center overflow-hidden rounded text-muted-foreground opacity-0 transition-colors hover:bg-foreground/10 hover:text-foreground group-hover:ml-1.5 group-hover:w-5 group-hover:opacity-100 group-data-[selected=true]:ml-1.5 group-data-[selected=true]:w-5 group-data-[selected=true]:opacity-100 focus-visible:ml-1.5 focus-visible:w-5 focus-visible:opacity-100"
          onClick={(event) => {
            event.stopPropagation()
            onTogglePin()
          }}
        >
          {item.pinned ? (
            <PinOffIcon className="size-3" />
          ) : (
            <PinIcon className="size-3" />
          )}
        </button>
        <RowMenu>
          <RowMenuButton
            label={`View actions for ${item.name}`}
            className="flex h-5 w-0 shrink-0 overflow-hidden p-0 text-muted-foreground opacity-0 hover:text-foreground group-hover:ml-1 group-hover:w-5 group-hover:opacity-100 group-data-[selected=true]:ml-1 group-data-[selected=true]:w-5 group-data-[selected=true]:opacity-100 focus-visible:ml-1 focus-visible:w-5 focus-visible:opacity-100 data-[state=open]:ml-1 data-[state=open]:w-5 data-[state=open]:opacity-100 [&_svg]:size-3.5"
          />
          <RowMenuContent className="w-48">
            {isCustom && item.can_edit && onEdit && (
              <RowMenuItem onSelect={onEdit} className="gap-2 text-xs">
                <PencilIcon className="size-3.5" />
                Edit...
              </RowMenuItem>
            )}
            {isCustom && onDuplicate && (
              <RowMenuItem
                disabled={duplicateBlockedReason !== null}
                title={duplicateBlockedReason ?? undefined}
                onSelect={onDuplicate}
                className="gap-2 text-xs"
              >
                <LayersPlusIcon className="size-3.5" />
                Duplicate...
              </RowMenuItem>
            )}
            {isCustom && <RowMenuSeparator />}
            <RowMenuItem onSelect={onTogglePin} className="gap-2 text-xs">
              {item.pinned ? (
                <PinOffIcon className="size-3.5" />
              ) : (
                <PinIcon className="size-3.5" />
              )}
              {item.pinned ? "Unpin from sidebar" : "Pin to sidebar"}
            </RowMenuItem>
            {defaultMenuItem}
            <RowMenuItem onSelect={onCopyLink} className="gap-2 text-xs">
              <LinkIcon className="size-3.5" />
              Copy link
            </RowMenuItem>
            {isCustom && item.can_edit && onDelete && (
              <>
                <RowMenuSeparator />
                <RowMenuItem
                  onSelect={onDelete}
                  className="gap-2 text-xs text-destructive focus:text-destructive"
                >
                  <Trash2Icon className="size-3.5" />
                  Delete
                </RowMenuItem>
              </>
            )}
          </RowMenuContent>
        </RowMenu>
      </CommandItem>
    </RowMenuTarget>
  )
}

interface AllViewsMenuItemRowProps {
  label: string
  value: string
  isActive: boolean
  hasCustomDefault: boolean
  canUpdateWorkspace: boolean
  isUpdatingDefault?: boolean
  onSelect: () => void
  onSetAsDefault: () => void
}

/**
 * The "All cases" / "All runs" / "All sessions" row at the top of the view menu.
 *
 * When a custom or built-in default view is set and the user can update
 * workspace settings, offers "Set as default" via hover `...` or right-click
 * to reset back to the unfiltered list.
 */
export function AllViewsMenuItemRow({
  label,
  value,
  isActive,
  hasCustomDefault,
  canUpdateWorkspace,
  isUpdatingDefault = false,
  onSelect,
  onSetAsDefault,
}: AllViewsMenuItemRowProps) {
  const showDefaultAction = hasCustomDefault && canUpdateWorkspace

  const row = (
    <CommandItem
      value={value}
      onSelect={onSelect}
      data-view-actions={showDefaultAction ? "" : undefined}
      className={cn(
        "group flex items-center gap-0 text-xs",
        isActive && "bg-foreground/5 dark:bg-foreground/10"
      )}
    >
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {showDefaultAction && (
        <RowMenu>
          <RowMenuButton
            label={`View actions for ${label}`}
            className="flex h-5 w-0 shrink-0 overflow-hidden p-0 text-muted-foreground opacity-0 hover:text-foreground group-hover:ml-1 group-hover:w-5 group-hover:opacity-100 group-data-[selected=true]:ml-1 group-data-[selected=true]:w-5 group-data-[selected=true]:opacity-100 focus-visible:ml-1 focus-visible:w-5 focus-visible:opacity-100 data-[state=open]:ml-1 data-[state=open]:w-5 data-[state=open]:opacity-100 [&_svg]:size-3.5"
          />
          <RowMenuContent className="w-48">
            <RowMenuItem
              disabled={isUpdatingDefault}
              onSelect={onSetAsDefault}
              className="gap-2 text-xs"
            >
              <StarIcon className="size-3.5" />
              Set as default
            </RowMenuItem>
          </RowMenuContent>
        </RowMenu>
      )}
    </CommandItem>
  )

  if (!showDefaultAction) {
    return row
  }

  return <RowMenuTarget>{row}</RowMenuTarget>
}
