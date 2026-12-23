"use client"

import { Check, ChevronDown, X } from "lucide-react"
import { useState } from "react"
import { Button } from "@/components/ui/button"
import { ButtonGroup, ButtonGroupText } from "@/components/ui/button-group"
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"

/** An operation available for the current selection. */
export interface BulkAction {
  id?: string
  label: string
  run: () => void
  disabled?: boolean
  destructive?: boolean
  selected?: boolean
  keepOpen?: boolean
}

/** Selected-count controls and searchable keyboard-accessible bulk actions. */
export function BulkActionsPalette({
  count,
  countLabel = `${count} selected`,
  clear,
  clearLabel = "Clear selection",
  actions,
  busy,
}: {
  count: number
  countLabel?: string
  clear?: () => void
  clearLabel?: string
  actions: BulkAction[]
  busy?: boolean
}) {
  const [open, setOpen] = useState(false)
  if (!count) return null

  return (
    <ButtonGroup>
      <ButtonGroupText className="h-7 px-2 text-xs">
        {countLabel}
        {clear && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-5"
            aria-label={clearLabel}
            disabled={busy}
            onClick={clear}
          >
            <X className="size-3.5" />
          </Button>
        )}
      </ButtonGroupText>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7"
            disabled={busy || !actions.length}
          >
            Actions <ChevronDown className="size-3" />
          </Button>
        </PopoverTrigger>
        <PopoverContent align="end" className="w-60 p-0">
          <Command label="Search bulk actions">
            <CommandInput placeholder="Search actions..." />
            <CommandList>
              <CommandEmpty>No matching actions</CommandEmpty>
              {actions.map(
                ({
                  id,
                  label,
                  run,
                  disabled,
                  destructive,
                  selected,
                  keepOpen,
                }) => (
                  <CommandItem
                    key={id ?? label}
                    value={id ?? label}
                    keywords={[label]}
                    disabled={busy || disabled}
                    className={destructive ? "text-destructive" : undefined}
                    onSelect={() => {
                      if (!keepOpen) setOpen(false)
                      run()
                    }}
                  >
                    {label}
                    {selected && (
                      <Check
                        className="ml-auto size-3.5"
                        aria-label="Selected"
                      />
                    )}
                  </CommandItem>
                )
              )}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </ButtonGroup>
  )
}
