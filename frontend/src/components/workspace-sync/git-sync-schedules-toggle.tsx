"use client"

import { CalendarClockIcon } from "lucide-react"
import { type KeyboardEvent, useId, useRef } from "react"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { cn } from "@/lib/utils"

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

const ARROW_STEPS: Record<string, number> = {
  ArrowLeft: -1,
  ArrowUp: -1,
  ArrowRight: 1,
  ArrowDown: 1,
}

const OPTION_CLASS_NAME =
  "flex h-full items-center px-2.5 text-xs font-medium transition-colors disabled:pointer-events-none disabled:opacity-50"

/**
 * Include or exclude workflow schedules in a push or pull. What each choice
 * does for the direction is in its tooltip.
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
  const labelId = useId()
  const optionRefs = useRef<(HTMLButtonElement | null)[]>([])
  const hints = SCHEDULE_HINTS[direction]
  const options = [
    { value: true, label: "Include", hint: hints.include },
    { value: false, label: "Exclude", hint: hints.exclude },
  ]
  // Radio group keyboard model: arrows move the choice, one tab stop.
  function handleKeyDown(event: KeyboardEvent, index: number) {
    const step = ARROW_STEPS[event.key]
    if (step === undefined) return
    event.preventDefault()
    const next = (index + step + options.length) % options.length
    onIncludeChange(options[next].value)
    optionRefs.current[next]?.focus()
  }
  return (
    <div className="flex shrink-0 items-center gap-2">
      <span
        id={labelId}
        className="flex items-center gap-1.5 text-xs text-muted-foreground"
      >
        <CalendarClockIcon className="size-3.5" />
        Schedules
      </span>
      <TooltipProvider delayDuration={150}>
        <div
          role="radiogroup"
          aria-labelledby={labelId}
          className="flex h-7 overflow-hidden rounded-md border"
        >
          {options.map((option, index) => {
            const isActive = option.value === include
            return (
              <Tooltip key={option.label}>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={isActive}
                    tabIndex={isActive ? 0 : -1}
                    ref={(element) => {
                      optionRefs.current[index] = element
                    }}
                    disabled={disabled}
                    onClick={() => onIncludeChange(option.value)}
                    onKeyDown={(event) => handleKeyDown(event, index)}
                    className={cn(
                      OPTION_CLASS_NAME,
                      index > 0 && "border-l",
                      isActive
                        ? "bg-background text-foreground"
                        : "bg-accent text-muted-foreground hover:bg-muted/50"
                    )}
                  >
                    {option.label}
                  </button>
                </TooltipTrigger>
                <TooltipContent className="max-w-64">
                  {option.hint}
                </TooltipContent>
              </Tooltip>
            )
          })}
        </div>
      </TooltipProvider>
    </div>
  )
}
