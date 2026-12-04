"use client"

import {
  BrickWallIcon,
  createLucideIcon,
  type LucideIcon,
  NetworkIcon,
  PlusIcon,
  RadarIcon,
  RotateCcwIcon,
  ShieldCheckIcon,
  VenetianMaskIcon,
  XIcon,
} from "lucide-react"
import { useMemo, useState } from "react"
import type { DefendTactic, DefendTechniqueRead } from "@/client"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { CheckIndicator } from "@/components/ui/check-indicator"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"

/** D3FEND tactics in matrix order. */
export const DEFEND_TACTICS: DefendTactic[] = [
  "Model",
  "Harden",
  "Detect",
  "Isolate",
  "Deceive",
  "Evict",
  "Restore",
]

// lucide `square-arrow-right-exit`, which is newer than the installed lucide-react
const SquareArrowRightExitIcon = createLucideIcon("square-arrow-right-exit", [
  ["path", { d: "M11 12h10", key: "1" }],
  ["path", { d: "m17 16 4-4-4-4", key: "2" }],
  [
    "path",
    {
      d: "M21 6.33V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-1.33",
      key: "3",
    },
  ],
])

/** Icon for each D3FEND tactic. */
export const DEFEND_TACTIC_ICONS: Record<DefendTactic, LucideIcon> = {
  Model: NetworkIcon,
  Harden: ShieldCheckIcon,
  Detect: RadarIcon,
  Isolate: BrickWallIcon,
  Deceive: VenetianMaskIcon,
  Evict: SquareArrowRightExitIcon,
  Restore: RotateCcwIcon,
}

/** A D3FEND tactic's icon and name. */
export function DefendTacticLabel({ tactic }: { tactic: DefendTactic }) {
  const Icon = DEFEND_TACTIC_ICONS[tactic]
  return (
    <span className="flex items-center gap-1.5">
      <Icon className="size-3 shrink-0" />
      {tactic}
    </span>
  )
}

const MAX_ROW_BADGES = 2
const badgeFocusClassName =
  "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
// Badges shrink and truncate so the `+N` badge after them stays visible
const badgeClassName = `h-5 min-w-0 shrink px-2 text-[10px] font-normal ${badgeFocusClassName}`

function techniqueTooltip(technique: DefendTechniqueRead): string {
  if (!technique.name) {
    return "Not in this version's catalog"
  }
  return `${technique.name} · ${technique.tactic}`
}

/** Depth of each technique in the D3FEND tree, for indenting the picker. */
function techniqueDepths(techniques: DefendTechniqueRead[]) {
  const parents = new Map(techniques.map((t) => [t.id, t.parent_id]))
  const depths = new Map<string, number>()
  for (const technique of techniques) {
    let depth = 0
    let parent = technique.parent_id
    while (parent) {
      depth += 1
      parent = parents.get(parent)
    }
    depths.set(technique.id, depth)
  }
  return depths
}

/** Props for {@link DefendTechniqueBadges} and {@link DefendTacticBadges}. */
export interface DefendBadgesProps {
  techniques: DefendTechniqueRead[]
}

/** Badges for the first few labels, then a `+N` badge listing the rest on hover. */
function OverflowBadges({
  items,
}: {
  items: {
    key: string
    icon?: LucideIcon
    prefix?: string
    label: string
    tooltip?: string
  }[]
}) {
  if (items.length === 0) {
    return null
  }
  const shown = items.slice(0, MAX_ROW_BADGES)
  const hidden = items.slice(MAX_ROW_BADGES)
  return (
    <div className="flex min-w-0 items-center gap-1">
      {shown.map((item) => (
        <Tooltip key={item.key}>
          <TooltipTrigger asChild>
            <Badge
              variant="outline"
              tabIndex={item.tooltip ? 0 : undefined}
              className={badgeClassName}
            >
              {item.icon ? (
                <item.icon className="mr-1 size-3 shrink-0 text-muted-foreground" />
              ) : null}
              {item.prefix ? (
                <span className="mr-1 shrink-0 font-mono text-muted-foreground">
                  {item.prefix}
                </span>
              ) : null}
              <span className="truncate">{item.label}</span>
            </Badge>
          </TooltipTrigger>
          {item.tooltip ? (
            <TooltipContent>{item.tooltip}</TooltipContent>
          ) : null}
        </Tooltip>
      ))}
      {hidden.length > 0 ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <Badge
              variant="outline"
              tabIndex={0}
              className={`h-5 shrink-0 px-1.5 text-[10px] font-normal ${badgeFocusClassName}`}
            >
              +{hidden.length}
            </Badge>
          </TooltipTrigger>
          <TooltipContent>
            {hidden.map((item) => (
              <div key={item.key}>
                {item.prefix ? `${item.prefix} ` : null}
                {item.tooltip ?? item.label}
              </div>
            ))}
          </TooltipContent>
        </Tooltip>
      ) : null}
    </div>
  )
}

/** D3FEND technique IDs and names, with the full name and tactic on hover. */
export function DefendTechniqueBadges({ techniques }: DefendBadgesProps) {
  return (
    <OverflowBadges
      items={techniques.map((technique) => ({
        key: technique.id,
        prefix: technique.id,
        label: technique.name ?? "Unknown",
        tooltip: techniqueTooltip(technique),
      }))}
    />
  )
}

/** The distinct D3FEND tactics of a set of techniques, in matrix order. */
export function DefendTacticBadges({ techniques }: DefendBadgesProps) {
  const tactics = new Set(techniques.map((technique) => technique.tactic))
  return (
    <OverflowBadges
      items={DEFEND_TACTICS.filter((tactic) => tactics.has(tactic)).map(
        (tactic) => ({
          key: tactic,
          icon: DEFEND_TACTIC_ICONS[tactic],
          label: tactic,
        })
      )}
    />
  )
}

/** Props for {@link DefendTechniquePicker}. */
export interface DefendTechniquePickerProps {
  /** Selected technique IDs. */
  value: string[]
  onChange: (value: string[]) => void
  /** Catalog techniques in matrix order. */
  techniques: DefendTechniqueRead[]
  /** Read models of the saved techniques, to label IDs missing from the catalog. */
  saved?: DefendTechniqueRead[]
  disabled?: boolean
}

/** Pick MITRE D3FEND techniques, grouped by tactic and indented by hierarchy. */
export function DefendTechniquePicker({
  value,
  onChange,
  techniques,
  saved = [],
  disabled,
}: DefendTechniquePickerProps) {
  const [open, setOpen] = useState(false)
  const depths = useMemo(() => techniqueDepths(techniques), [techniques])
  const byId = useMemo(() => {
    const map = new Map(saved.map((t) => [t.id, t]))
    for (const technique of techniques) {
      map.set(technique.id, technique)
    }
    return map
  }, [techniques, saved])
  const selected = new Set(value)

  function toggle(id: string) {
    const next = new Set(value)
    if (next.has(id)) {
      next.delete(id)
    } else {
      next.add(id)
    }
    onChange([...next].sort())
  }

  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {value.map((id) => {
        const technique = byId.get(id) ?? { id }
        return (
          <Badge
            key={id}
            variant="secondary"
            className="h-6 gap-1 pl-2 pr-1 text-xs font-normal"
          >
            <span className="font-mono text-[11px]">{id}</span>
            <span className="text-muted-foreground">
              {technique.name ?? "Unknown"}
            </span>
            <button
              type="button"
              aria-label={`Remove ${id}`}
              className="rounded-sm p-0.5 hover:bg-muted"
              disabled={disabled}
              onClick={() => toggle(id)}
            >
              <XIcon className="size-3" />
            </button>
          </Badge>
        )
      })}
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-6 gap-1 px-2 text-xs"
            disabled={disabled}
          >
            <PlusIcon className="size-3" />
            Add technique
          </Button>
        </PopoverTrigger>
        <PopoverContent
          className="w-[360px] p-0"
          align="start"
          portal
          // The portal sits outside the dialog's scroll lock, which cancels
          // wheel and touch scrolling that reaches the document
          onWheel={(event) => event.stopPropagation()}
          onTouchMove={(event) => event.stopPropagation()}
        >
          <Command>
            <CommandInput
              placeholder="Search D3FEND techniques..."
              className="text-xs"
            />
            <CommandList className="max-h-72">
              <CommandEmpty>No techniques found.</CommandEmpty>
              {DEFEND_TACTICS.map((tactic) => {
                const inTactic = techniques.filter((t) => t.tactic === tactic)
                if (inTactic.length === 0) {
                  return null
                }
                return (
                  <CommandGroup
                    key={tactic}
                    heading={<DefendTacticLabel tactic={tactic} />}
                  >
                    {inTactic.map((technique) => {
                      const checked = selected.has(technique.id)
                      return (
                        <CommandItem
                          key={technique.id}
                          value={`${technique.id} ${technique.name}`}
                          className="group text-xs"
                          onSelect={() => toggle(technique.id)}
                        >
                          <CheckIndicator checked={checked} />
                          <span
                            className="truncate"
                            style={{
                              paddingLeft: `${(depths.get(technique.id) ?? 0) * 12}px`,
                            }}
                          >
                            {technique.name}
                          </span>
                          <span className="ml-auto font-mono text-[10px] text-muted-foreground">
                            {technique.id}
                          </span>
                          {checked && (
                            <span className="sr-only">{", selected"}</span>
                          )}
                        </CommandItem>
                      )
                    })}
                  </CommandGroup>
                )
              })}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  )
}
