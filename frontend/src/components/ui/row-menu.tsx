"use client"

import { MoreHorizontalIcon } from "lucide-react"
import {
  type ComponentProps,
  type ComponentRef,
  createContext,
  forwardRef,
  type ReactElement,
  useContext,
  useEffect,
  useState,
} from "react"
import { Button } from "@/components/ui/button"
import {
  ContextMenu,
  ContextMenuCheckboxItem,
  ContextMenuContent,
  ContextMenuGroup,
  ContextMenuItem,
  ContextMenuLabel,
  ContextMenuPortal,
  ContextMenuRadioGroup,
  ContextMenuRadioItem,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "@/components/ui/context-menu"
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuPortal,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { cn } from "@/lib/utils"

const RowMenuRegistration = createContext<((hasMenu: boolean) => void) | null>(
  null
)
const IsRowContextMenu = createContext(false)

/** Makes a single row the right-click target for its overflow menu. */
export function RowMenuTarget({
  children,
  onOpenChange,
  modal,
}: {
  children: ReactElement
  onOpenChange?: (open: boolean) => void
  modal?: boolean
}) {
  const [hasMenu, setHasMenu] = useState(false)
  return (
    <RowMenuRegistration.Provider value={setHasMenu}>
      <ContextMenu onOpenChange={onOpenChange} modal={modal}>
        <ContextMenuTrigger
          asChild
          disabled={!hasMenu}
          onContextMenu={(event) => {
            if (
              event.target instanceof Node &&
              !event.currentTarget.contains(event.target)
            ) {
              event.preventDefault()
            }
          }}
        >
          {children}
        </ContextMenuTrigger>
      </ContextMenu>
    </RowMenuRegistration.Provider>
  )
}

/** The anchored entry point for a row's actions. */
export const RowMenu = DropdownMenu

/** Standard compact overflow button, including keyboard-focus visibility. */
export function RowMenuButton({
  className,
  label = "Open menu",
}: {
  className?: string
  label?: string
}) {
  return (
    <DropdownMenuTrigger asChild>
      <Button
        variant="ghost"
        type="button"
        size="icon"
        className={cn("size-7 shrink-0 p-0", className)}
        onClick={(event) => event.stopPropagation()}
        aria-label={label}
      >
        <MoreHorizontalIcon className="size-4" />
      </Button>
    </DropdownMenuTrigger>
  )
}

/** Renders the same item tree in the anchored and cursor-positioned menus. */
export function RowMenuContent({
  children,
  align = "end",
  className,
  onClick,
  ...props
}: ComponentProps<typeof DropdownMenuContent>) {
  const register = useContext(RowMenuRegistration)
  useEffect(() => {
    register?.(true)
    return () => register?.(false)
  }, [register])

  const stopRowClick: typeof onClick = (event) => {
    event.stopPropagation()
    onClick?.(event)
  }
  return (
    <>
      <DropdownMenuContent
        {...props}
        align={align}
        className={className}
        onClick={stopRowClick}
      >
        {children}
      </DropdownMenuContent>
      {register && (
        <ContextMenuContent
          className={className}
          onClick={stopRowClick}
          onCloseAutoFocus={props.onCloseAutoFocus}
        >
          <RowMenuContextItems>{children}</RowMenuContextItems>
        </ContextMenuContent>
      )}
    </>
  )
}

/** Selects the right-click variant for menu items in a virtualized grid. */
export function RowMenuContextItems({
  children,
}: {
  children: ComponentProps<typeof ContextMenuContent>["children"]
}) {
  return <IsRowContextMenu.Provider value>{children}</IsRowContextMenu.Provider>
}

/** Menu item shared by both invocation methods. */
export const RowMenuItem = forwardRef<
  ComponentRef<typeof DropdownMenuItem>,
  ComponentProps<typeof DropdownMenuItem>
>(function RowMenuItem(props, ref) {
  const Item = useContext(IsRowContextMenu) ? ContextMenuItem : DropdownMenuItem
  return (
    <Item
      {...props}
      ref={ref}
      className={cn("py-1 text-xs", props.className)}
    />
  )
})

/** Menu checkbox shared by both invocation methods. */
export function RowMenuCheckboxItem(
  props: ComponentProps<typeof DropdownMenuCheckboxItem>
) {
  const Item = useContext(IsRowContextMenu)
    ? ContextMenuCheckboxItem
    : DropdownMenuCheckboxItem
  return <Item {...props} className={cn("py-1 text-xs", props.className)} />
}

/** Radio group shared by both invocation methods. */
export function RowMenuRadioGroup(
  props: ComponentProps<typeof DropdownMenuRadioGroup>
) {
  const Group = useContext(IsRowContextMenu)
    ? ContextMenuRadioGroup
    : DropdownMenuRadioGroup
  return <Group {...props} />
}

/** Radio item shared by both invocation methods. */
export function RowMenuRadioItem(
  props: ComponentProps<typeof DropdownMenuRadioItem>
) {
  const Item = useContext(IsRowContextMenu)
    ? ContextMenuRadioItem
    : DropdownMenuRadioItem
  return <Item {...props} className={cn("py-1 text-xs", props.className)} />
}

/** Menu separator shared by both invocation methods. */
export function RowMenuSeparator(
  props: ComponentProps<typeof DropdownMenuSeparator>
) {
  const Separator = useContext(IsRowContextMenu)
    ? ContextMenuSeparator
    : DropdownMenuSeparator
  return <Separator {...props} />
}

/** Menu label shared by both invocation methods. */
export function RowMenuLabel(props: ComponentProps<typeof DropdownMenuLabel>) {
  const Label = useContext(IsRowContextMenu)
    ? ContextMenuLabel
    : DropdownMenuLabel
  return <Label {...props} className={cn("py-1 text-xs", props.className)} />
}

/** Menu group shared by both invocation methods. */
export function RowMenuGroup(props: ComponentProps<typeof DropdownMenuGroup>) {
  const Group = useContext(IsRowContextMenu)
    ? ContextMenuGroup
    : DropdownMenuGroup
  return <Group {...props} />
}

/** Submenu shared by both invocation methods. */
export function RowMenuSub(props: ComponentProps<typeof DropdownMenuSub>) {
  const Sub = useContext(IsRowContextMenu) ? ContextMenuSub : DropdownMenuSub
  return <Sub {...props} />
}

/** Submenu portal shared by both invocation methods. */
export function RowMenuPortal(
  props: ComponentProps<typeof DropdownMenuPortal>
) {
  const Portal = useContext(IsRowContextMenu)
    ? ContextMenuPortal
    : DropdownMenuPortal
  return <Portal {...props} />
}

/** Submenu content shared by both invocation methods. */
export function RowMenuSubContent(
  props: ComponentProps<typeof DropdownMenuSubContent>
) {
  const Content = useContext(IsRowContextMenu)
    ? ContextMenuSubContent
    : DropdownMenuSubContent
  return <Content {...props} />
}

/** Submenu trigger shared by both invocation methods. */
export function RowMenuSubTrigger(
  props: ComponentProps<typeof DropdownMenuSubTrigger>
) {
  const Trigger = useContext(IsRowContextMenu)
    ? ContextMenuSubTrigger
    : DropdownMenuSubTrigger
  return <Trigger {...props} className={cn("py-1 text-xs", props.className)} />
}
