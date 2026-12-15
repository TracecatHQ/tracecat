"use client"

import { Loader2, Search } from "lucide-react"
import { useMemo, useRef, useState } from "react"
import {
  type AgentCatalogRead,
  clearCatalogModelMatch,
  getCatalogModelMatch,
  type ModelMatchCandidateRead,
  setCatalogModelMatch,
} from "@/client"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { CheckIndicator } from "@/components/ui/check-indicator"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Kbd } from "@/components/ui/kbd"
import { toast } from "@/components/ui/use-toast"
import { useDebounce } from "@/hooks"
import { getApiErrorDetail } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"
import { cn } from "@/lib/utils"

/** Match-related fields forwarded from {@link AgentCatalogRead} onto catalog row models. */
export type CatalogMatchFields = Pick<
  AgentCatalogRead,
  | "organization_id"
  | "matched_model_id"
  | "match_suggestions_dismissed"
  | "matched_entry"
  | "match_source"
  | "override_unavailable"
>

/** Pick the match-related fields from an {@link AgentCatalogRead} row. */
export function pickCatalogMatchFields(
  entry: AgentCatalogRead
): CatalogMatchFields {
  return {
    organization_id: entry.organization_id,
    matched_model_id: entry.matched_model_id,
    match_suggestions_dismissed: entry.match_suggestions_dismissed,
    matched_entry: entry.matched_entry,
    match_source: entry.match_source,
    override_unavailable: entry.override_unavailable,
  }
}

/** Minimal catalog row shape required by the bundled model match UI. */
export interface MatchableCatalogRow extends Partial<CatalogMatchFields> {
  id: string
  model_provider: string
  model_name: string
}

/** Props for the bundled model match override dialog. */
export interface ModelMatchPickerDialogProps {
  entry: MatchableCatalogRow | null
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Called when the user saves an override to a bundled catalog entry. */
  onSaveOverride: (catalogId: string, matchId: string) => Promise<void>
  /** Called when the user overrides the row to no price. */
  onClear: (catalogId: string) => Promise<void>
}

interface ProviderRailOption {
  id: string
  label: string
  count: number
}

const PROVIDER_ALL = "__all__"
const PROVIDER_BASE = "__base__"
const SEARCH_LIMIT = 50

/** Format a per-token USD rate as a compact USD-per-1M-tokens label. */
export function formatRatePerMillion(
  perToken: number | null | undefined
): string | null {
  if (perToken == null || !Number.isFinite(perToken) || perToken < 0) {
    return null
  }
  const perMillion = perToken * 1_000_000
  if (perMillion === 0) {
    return "$0"
  }
  if (perMillion >= 10) {
    return `$${perMillion.toFixed(2).replace(/\.00$/, "")}`
  }
  if (perMillion >= 0.01) {
    return `$${perMillion.toFixed(2)}`
  }
  return `$${perMillion.toFixed(4).replace(/0+$/, "").replace(/\.$/, "")}`
}

/** Build a compact estimated pricing summary string for a match candidate. */
export function formatMatchPricingSummary(
  candidate: Pick<
    ModelMatchCandidateRead,
    "input_cost_per_token" | "output_cost_per_token"
  >
): string {
  const inputRate = formatRatePerMillion(candidate.input_cost_per_token)
  const outputRate = formatRatePerMillion(candidate.output_cost_per_token)
  if (inputRate && outputRate) {
    return `est. ${inputRate} in / ${outputRate} out per 1M`
  }
  return "No price"
}

/** Format a token count concisely (for example, 200k or 1M). */
export function formatTokenCountShort(
  value: number | null | undefined
): string | null {
  if (value == null || !Number.isFinite(value) || value <= 0) {
    return null
  }
  if (value >= 1_000_000) {
    const millions = value / 1_000_000
    return `${Number.isInteger(millions) ? millions : millions.toFixed(1)}M`
  }
  if (value >= 1_000) {
    const thousands = Math.round(value / 1_000)
    return `${thousands}k`
  }
  return value.toLocaleString()
}

/** Format a human-readable label for a match candidate, including provider when present. */
export function getMatchCandidateLabel(
  candidate: Pick<
    ModelMatchCandidateRead,
    "match_id" | "name" | "provider_name" | "provider_model_id"
  >
): string {
  const modelLabel =
    candidate.name || candidate.provider_model_id || candidate.match_id
  if (candidate.provider_name) {
    return `${candidate.provider_name} · ${modelLabel}`
  }
  return modelLabel
}

/** Mutations and toast handlers for overriding or clearing a catalog model match. */
export function useCatalogModelMatch() {
  const queryClient = useQueryClient()

  function invalidateCatalog(catalogId: string) {
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-catalog"],
    })
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-model-access"],
    })
    void queryClient.invalidateQueries({
      queryKey: ["organization", "agent-catalog", catalogId, "model-match"],
    })
  }

  const setMutation = useMutation({
    mutationFn: async ({
      catalogId,
      matchId,
    }: {
      catalogId: string
      matchId: string
    }) => {
      return await setCatalogModelMatch({
        catalogId,
        requestBody: { match_id: matchId },
      })
    },
    meta: { suppressErrorToast: true },
    onSuccess: (_data, variables) => invalidateCatalog(variables.catalogId),
  })

  const clearMutation = useMutation({
    mutationFn: async (catalogId: string) => {
      return await clearCatalogModelMatch({ catalogId })
    },
    meta: { suppressErrorToast: true },
    onSuccess: (_data, catalogId) => invalidateCatalog(catalogId),
  })

  async function saveMatchOverride(catalogId: string, matchId: string) {
    try {
      const updated = await setMutation.mutateAsync({ catalogId, matchId })
      const matchLabel = updated.matched_entry
        ? getMatchCandidateLabel(updated.matched_entry)
        : matchId
      toast({
        title: "Model match updated",
        description: `${updated.model_name} now uses ${matchLabel} for estimated pricing and fallback limits.`,
      })
    } catch (error) {
      toast({
        title: "Override failed",
        description:
          getApiErrorDetail(error) ?? "Unable to save the bundled model match.",
        variant: "destructive",
      })
      throw error
    }
  }

  async function clearMatch(catalogId: string, modelName?: string) {
    try {
      const updated = await clearMutation.mutateAsync(catalogId)
      toast({
        title: "Model match cleared",
        description: `${modelName ?? updated.model_name} is now set to no price.`,
      })
    } catch (error) {
      toast({
        title: "Clear failed",
        description:
          getApiErrorDetail(error) ??
          "Unable to clear the bundled model match.",
        variant: "destructive",
      })
      throw error
    }
  }

  return {
    saveMatchOverride,
    clearMatch,
    isPending: setMutation.isPending || clearMutation.isPending,
  }
}

/** Inline match provenance ("Auto-matched" vs "Set by you"), estimated price, and override controls. */
export function ModelMatchStatusRow({
  disabled,
  model,
  onClearMatch,
  onOpenMatchPicker,
}: {
  disabled: boolean
  model: MatchableCatalogRow
  onClearMatch?: (model: MatchableCatalogRow) => Promise<void>
  onOpenMatchPicker?: (model: MatchableCatalogRow) => void
}) {
  const [clearPending, setClearPending] = useState(false)
  const source = model.match_source ?? "none"
  const activeEntry = model.matched_entry ?? null
  const isOverrideUnavailable = model.override_unavailable === true
  const isClearedByUser = source === "user" && activeEntry === null
  const canClear =
    onClearMatch !== undefined &&
    (activeEntry !== null || model.matched_model_id != null)

  function renderStatusLabel() {
    if (isOverrideUnavailable) {
      return (
        <span className="flex flex-wrap items-center gap-1.5">
          <span className="text-amber-600 dark:text-amber-400">
            Your match is no longer in the catalog
          </span>
          {activeEntry ? (
            <span>
              · Auto-matched:{" "}
              <span className="font-medium text-foreground">
                {getMatchCandidateLabel(activeEntry)}
              </span>{" "}
              · {formatMatchPricingSummary(activeEntry)}
            </span>
          ) : (
            <span>· Unmatched · No price</span>
          )}
        </span>
      )
    }

    if (isClearedByUser) {
      return (
        <span>
          <span className="font-medium text-foreground">Set by you</span> · No
          price
        </span>
      )
    }

    if (activeEntry) {
      const sourceLabel = source === "user" ? "Set by you" : "Auto-matched"
      return (
        <span>
          {sourceLabel}:{" "}
          <span className="font-medium text-foreground">
            {getMatchCandidateLabel(activeEntry)}
          </span>{" "}
          · {formatMatchPricingSummary(activeEntry)}
        </span>
      )
    }

    return <span>Unmatched · No price</span>
  }

  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      {renderStatusLabel()}
      {onOpenMatchPicker ? (
        <Button
          className="h-6 px-2 text-xs"
          disabled={disabled || clearPending}
          onClick={() => onOpenMatchPicker(model)}
          size="sm"
          type="button"
          variant="outline"
        >
          {activeEntry || isClearedByUser || isOverrideUnavailable
            ? "Change"
            : "Match model"}
        </Button>
      ) : null}
      {canClear ? (
        <Button
          className="h-6 px-2 text-xs"
          disabled={disabled || clearPending}
          onClick={async () => {
            setClearPending(true)
            try {
              await onClearMatch(model)
            } finally {
              setClearPending(false)
            }
          }}
          size="sm"
          type="button"
          variant="ghost"
        >
          {clearPending ? (
            <Loader2 className="mr-1 size-3 animate-spin" />
          ) : null}
          Clear
        </Button>
      ) : null}
    </div>
  )
}

function getProviderKey(candidate: ModelMatchCandidateRead): string {
  return candidate.provider_slug ?? PROVIDER_BASE
}

function getProviderLabel(candidate: ModelMatchCandidateRead): string {
  if (candidate.provider_name) {
    return candidate.provider_name
  }
  if (candidate.provider_slug) {
    return candidate.provider_slug
  }
  return "Base model (no price)"
}

/** Tool-picker-style dialog for overriding or clearing a catalog row's bundled model match. */
export function ModelMatchPickerDialog({
  entry,
  open,
  onOpenChange,
  onSaveOverride,
  onClear,
}: ModelMatchPickerDialogProps) {
  const searchRef = useRef<HTMLInputElement>(null)
  const openerRef = useRef<HTMLElement | null>(null)

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && entry ? (
        <DialogContent
          size="xl"
          onOpenAutoFocus={(event) => {
            event.preventDefault()
            openerRef.current =
              document.activeElement instanceof HTMLElement
                ? document.activeElement
                : null
            searchRef.current?.focus()
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault()
            openerRef.current?.focus()
          }}
          className="w-[min(94vw,960px)] max-w-none"
        >
          <PickerBody
            entry={entry}
            onClear={onClear}
            onOpenChange={onOpenChange}
            onSaveOverride={onSaveOverride}
            searchRef={searchRef}
          />
        </DialogContent>
      ) : null}
    </Dialog>
  )
}

function PickerBody({
  entry,
  onOpenChange,
  onSaveOverride,
  onClear,
  searchRef,
}: {
  entry: MatchableCatalogRow
  onOpenChange: (open: boolean) => void
  onSaveOverride: (catalogId: string, matchId: string) => Promise<void>
  onClear: (catalogId: string) => Promise<void>
  searchRef: React.RefObject<HTMLInputElement>
}) {
  const [queryInput, setQueryInput] = useState("")
  const [debouncedQuery] = useDebounce(queryInput.trim(), 200)
  const [providerFilter, setProviderFilter] = useState(PROVIDER_ALL)
  const isOverrideUnavailable = entry.override_unavailable === true
  const currentActiveMatchId = entry.matched_entry?.match_id ?? null
  const [selectedMatchId, setSelectedMatchId] = useState<string | null>(
    () => currentActiveMatchId
  )
  const [submitting, setSubmitting] = useState<"save" | "clear" | null>(null)

  const { data, isLoading, isFetching, isError } = useQuery({
    queryKey: [
      "organization",
      "agent-catalog",
      entry.id,
      "model-match",
      debouncedQuery,
    ],
    queryFn: () =>
      getCatalogModelMatch({
        catalogId: entry.id,
        query: debouncedQuery || undefined,
        limit: SEARCH_LIMIT,
      }),
    staleTime: 30_000,
  })

  const suggestions = data?.suggestions ?? []
  const activeEntry = data?.matched_entry ?? entry.matched_entry ?? null
  const activeSource = data?.match_source ?? entry.match_source ?? "none"
  const activeMatchId = activeEntry?.match_id ?? null
  const showUnavailableBanner =
    data?.override_unavailable ?? isOverrideUnavailable
  const canClear = activeEntry !== null || entry.matched_model_id != null

  const providerOptions = useMemo<ProviderRailOption[]>(() => {
    const grouped = new Map<string, ProviderRailOption>()
    for (const candidate of suggestions) {
      const key = getProviderKey(candidate)
      const existing = grouped.get(key)
      if (existing) {
        existing.count += 1
      } else {
        grouped.set(key, {
          id: key,
          label: getProviderLabel(candidate),
          count: 1,
        })
      }
    }
    return [
      { id: PROVIDER_ALL, label: "All providers", count: suggestions.length },
      ...grouped.values(),
    ]
  }, [suggestions])

  const effectiveProviderFilter = useMemo(() => {
    if (
      providerFilter === PROVIDER_ALL ||
      providerOptions.some((option) => option.id === providerFilter)
    ) {
      return providerFilter
    }
    return PROVIDER_ALL
  }, [providerFilter, providerOptions])

  const visibleCandidates = useMemo(() => {
    if (effectiveProviderFilter === PROVIDER_ALL) {
      return suggestions
    }
    return suggestions.filter(
      (candidate) => getProviderKey(candidate) === effectiveProviderFilter
    )
  }, [effectiveProviderFilter, suggestions])

  const selectedCandidate = useMemo(() => {
    if (!selectedMatchId) {
      return null
    }
    const fromResults = suggestions.find(
      (candidate) => candidate.match_id === selectedMatchId
    )
    if (fromResults) {
      return fromResults
    }
    if (activeEntry?.match_id === selectedMatchId) {
      return activeEntry
    }
    return null
  }, [activeEntry, selectedMatchId, suggestions])

  const isUnchangedUserOverride =
    activeSource === "user" &&
    !showUnavailableBanner &&
    selectedMatchId !== null &&
    selectedMatchId === activeMatchId
  const canSave =
    selectedMatchId !== null && !isUnchangedUserOverride && submitting === null

  async function handleSave() {
    if (!selectedMatchId || !canSave) {
      return
    }
    setSubmitting("save")
    try {
      await onSaveOverride(entry.id, selectedMatchId)
      onOpenChange(false)
    } finally {
      setSubmitting(null)
    }
  }

  async function handleClear() {
    if (!canClear || submitting !== null) {
      return
    }
    setSubmitting("clear")
    try {
      await onClear(entry.id)
      onOpenChange(false)
    } finally {
      setSubmitting(null)
    }
  }

  function getFooterSummary(): string {
    if (selectedCandidate) {
      return `Selected: ${getMatchCandidateLabel(selectedCandidate)} (${formatMatchPricingSummary(selectedCandidate)})`
    }
    if (selectedMatchId) {
      return `Selected: ${selectedMatchId}`
    }
    if (showUnavailableBanner) {
      return "Your match is no longer in the catalog. Pick a replacement or clear it."
    }
    return "Select a bundled model to override."
  }

  function renderCandidatePane() {
    if (isLoading) {
      return (
        <div className="flex flex-1 items-center justify-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="size-4 animate-spin" />
          Loading bundled models...
        </div>
      )
    }
    if (isError) {
      return (
        <div className="flex flex-1 items-center justify-center px-6 text-center text-sm text-destructive">
          Unable to load bundled model options. Try closing and reopening this
          dialog.
        </div>
      )
    }
    if (visibleCandidates.length === 0) {
      return (
        <div className="flex flex-1 items-center justify-center px-6 text-center text-sm text-muted-foreground">
          {debouncedQuery
            ? `No bundled models matched "${debouncedQuery}".`
            : "No bundled model matches found. Search by model name or provider above."}
        </div>
      )
    }
    return (
      <div role="listbox" aria-label="Bundled model matches">
        {visibleCandidates.map((candidate) => {
          const isSelected = selectedMatchId === candidate.match_id
          const isActive = activeMatchId === candidate.match_id
          const contextLabel = formatTokenCountShort(candidate.max_input_tokens)
          const outputLabel = formatTokenCountShort(candidate.max_output_tokens)
          const hasReasoning = (candidate.reasoning_levels ?? []).some(
            (level) => level !== "off"
          )
          const metaParts = [
            candidate.provider_model_id ?? candidate.match_id,
            contextLabel ? `${contextLabel} ctx` : null,
            outputLabel ? `${outputLabel} out` : null,
            hasReasoning ? "Reasoning" : null,
          ].filter(Boolean)

          return (
            <button
              key={candidate.match_id}
              type="button"
              role="option"
              aria-selected={isSelected}
              onClick={() => setSelectedMatchId(candidate.match_id)}
              className={cn(
                "group flex w-full items-center gap-3 border-b border-border/50 px-4 py-3 text-left transition-colors last:border-b-0 hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
                isSelected && "bg-muted/70"
              )}
            >
              <CheckIndicator
                checked={isSelected}
                className="rounded-full group-hover:opacity-100"
              />
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="truncate text-sm font-medium">
                    {candidate.name ||
                      candidate.provider_model_id ||
                      candidate.match_id}
                  </span>
                  {candidate.provider_name ? (
                    <Badge variant="outline" className="text-[11px]">
                      {candidate.provider_name}
                    </Badge>
                  ) : null}
                  {isActive ? (
                    <Badge variant="secondary" className="text-[11px]">
                      {activeSource === "user" ? "Set by you" : "Auto-matched"}
                    </Badge>
                  ) : null}
                </div>
                <p className="truncate text-xs text-muted-foreground">
                  {metaParts.join(" · ")}
                </p>
              </div>
              <div className="flex shrink-0 flex-col items-end gap-1 text-right">
                <span className="text-xs font-medium tabular-nums">
                  {formatMatchPricingSummary(candidate)}
                </span>
                {candidate.has_long_context_pricing ? (
                  <Badge variant="outline" className="text-[10px]">
                    Tiered
                  </Badge>
                ) : null}
              </div>
            </button>
          )
        })}
      </div>
    )
  }

  return (
    <>
      <DialogHeader>
        <div className="flex flex-wrap items-center gap-2">
          <DialogTitle>Override model match</DialogTitle>
          <Badge variant="outline">{entry.model_name}</Badge>
          <Badge variant="secondary">{entry.model_provider}</Badge>
        </div>
        <DialogDescription>
          Pick a bundled catalog entry to override estimated per-token rates,
          fallback limits, and reasoning levels, or clear to record no price.
          Overrides persist across catalog refreshes.
        </DialogDescription>
      </DialogHeader>

      <DialogBody className="gap-0 p-0">
        {showUnavailableBanner ? (
          <div className="shrink-0 border-b px-4 py-2 text-xs text-amber-600 dark:text-amber-400">
            Your match is no longer in the catalog.
            {activeEntry
              ? ` Falling back to ${getMatchCandidateLabel(activeEntry)}.`
              : " Pick a replacement or clear it."}
          </div>
        ) : null}

        <div className="flex h-12 shrink-0 items-center gap-3 border-b px-4">
          <Search className="size-4 text-muted-foreground" />
          <input
            ref={searchRef}
            aria-label="Search bundled models and providers"
            value={queryInput}
            onChange={(event) => {
              setQueryInput(event.target.value)
              setProviderFilter(PROVIDER_ALL)
            }}
            placeholder="Search bundled models or providers (for example Anthropic, OpenAI, OpenRouter)..."
            className="h-9 min-w-0 flex-1 border-0 bg-transparent text-sm outline-none focus-visible:ring-0"
          />
          {isFetching ? (
            <Loader2 className="size-4 animate-spin text-muted-foreground" />
          ) : null}
          <Kbd>esc</Kbd>
        </div>

        <div className="flex min-h-0 flex-1">
          <nav
            aria-label="Model providers"
            className="w-48 shrink-0 overflow-y-auto border-r py-2 md:w-60"
          >
            {providerOptions.map((option) => {
              const active = effectiveProviderFilter === option.id
              return (
                <button
                  key={option.id}
                  type="button"
                  aria-current={active ? "true" : undefined}
                  onClick={() => setProviderFilter(option.id)}
                  className={cn(
                    "flex h-9 w-full items-center justify-between gap-2 px-4 text-left text-xs hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
                    active && "bg-muted font-medium"
                  )}
                >
                  <span className="truncate">{option.label}</span>
                  <span className="shrink-0 tabular-nums text-muted-foreground">
                    {option.count}
                  </span>
                </button>
              )
            })}
          </nav>

          <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
            {renderCandidatePane()}
          </div>
        </div>
      </DialogBody>

      <DialogFooter>
        <span className="mr-auto min-w-0 truncate text-xs text-muted-foreground">
          {getFooterSummary()}
        </span>
        {canClear ? (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={submitting !== null}
            onClick={() => {
              void handleClear()
            }}
          >
            {submitting === "clear" ? (
              <Loader2 className="mr-1.5 size-3.5 animate-spin" />
            ) : null}
            Clear (no price)
          </Button>
        ) : null}
        <Button
          type="button"
          size="sm"
          disabled={!canSave}
          onClick={() => {
            void handleSave()
          }}
        >
          {submitting === "save" ? (
            <Loader2 className="mr-1.5 size-3.5 animate-spin" />
          ) : null}
          Save override
        </Button>
      </DialogFooter>
    </>
  )
}
