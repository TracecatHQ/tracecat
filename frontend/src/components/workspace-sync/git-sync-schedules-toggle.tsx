"use client"

import { CalendarClockIcon, ChevronDownIcon } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"

/** Which way a Git sync moves workflow schedules. */
export type GitSyncSchedulesDirection = "push" | "pull"

const SCHEDULE_HINTS: Record<
  GitSyncSchedulesDirection,
  { include: string; exclude: string }
> = {
  push: {
    include: "Workflow schedules are written to Git.",
    exclude: "Workflow files are pushed without their schedules.",
  },
  pull: {
    include: "Workflow schedules in Git replace this workspace's schedules.",
    exclude: "This workspace's workflow schedules stay as they are.",
  },
}

/**
 * Choose whether workflow schedules are included in a push or pull.
 */
export function GitSyncSchedulesToggle({
  direction,
  include,
  disabled = false,
  onIncludeChange,
}: {
  direction: GitSyncSchedulesDirection
  include: boolean
  disabled?: boolean
  onIncludeChange: (include: boolean) => void
}) {
  const hints = SCHEDULE_HINTS[direction]
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          disabled={disabled}
          className={`h-7 gap-1.5 px-2 text-xs ${
            include ? "text-foreground" : "text-muted-foreground"
          }`}
        >
          <CalendarClockIcon className="size-3.5" />
          Schedules {include ? "included" : "excluded"}
          <ChevronDownIcon className="size-3" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        side="top"
        align="start"
        avoidCollisions={false}
        className="w-72 max-h-[var(--radix-dropdown-menu-content-available-height)] overflow-y-auto"
      >
        <DropdownMenuLabel>Schedules</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={include ? "include" : "exclude"}
          onValueChange={(value) => onIncludeChange(value === "include")}
        >
          <DropdownMenuRadioItem value="include" className="items-start">
            <span className="flex flex-col gap-0.5">
              <span className="font-medium">Include</span>
              <span className="text-xs text-muted-foreground">
                {hints.include}
              </span>
            </span>
          </DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="exclude" className="items-start">
            <span className="flex flex-col gap-0.5">
              <span className="font-medium">Exclude</span>
              <span className="text-xs text-muted-foreground">
                {hints.exclude}
              </span>
            </span>
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
