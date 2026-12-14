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
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog"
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
  | "suggested_match"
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
    suggested_match: entry.suggested_match,
  }
}

/** Minimal catalog row shape required by the bundled model match UI. */
export interface MatchableCatalogRow extends Partial<CatalogMatchFields> {
  id: string
  model_provider: string
  model_name: string
}

/** Props for the bundled model match picker dialog. */
export interface ModelMatchPickerDialogProps {
  entry: MatchableCatalogRow | null
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Called only when the user explicitly clicks Confirm match. */
  onConfirm: (catalogId: string, matchId: string) => Promise<void>
  /** Called only when the user explicitly clicks Clear match. */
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

/** Build a compact pricing summary string for a match candidate. */
export function formatMatchPricingSummary(
  candidate: Pick<
    ModelMatchCandidateRead,
    "input_cost_per_token" | "output_cost_per_token"
  >
): string {
  const inputRate = formatRatePerMillion(candidate.input_cost_per_token)
  const outputRate = formatRatePerMillion(candidate.output_cost_per_token)
  if (inputRate && outputRate) {
    return `${inputRate} in / ${outputRate} out per 1M`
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

/** Mutations and toast handlers for confirming or clearing a catalog model match. */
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

  async function confirmMatch(catalogId: string, matchId: string) {
    try {
      const updated = await setMutation.mutateAsync({ catalogId, matchId })
      const matchLabel = updated.matched_entry
        ? getMatchCandidateLabel(updated.matched_entry)
        : matchId
      toast({
        title: "Model match confirmed",
        description: `${updated.model_name} now uses ${matchLabel} for pricing and fallback limits.`,
      })
    } catch (error) {
      toast({
        title: "Match failed",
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
        description: `${modelName ?? updated.model_name} no longer inherits bundled pricing or limits.`,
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
    confirmMatch,
    clearMatch,
    isPending: setMutation.isPending || clearMutation.isPending,
  }
}

/** Inline match status and single-click confirm/change/clear controls for a catalog row. */
export function ModelMatchStatusRow({
  disabled,
  model,
  onClearMatch,
  onConfirmMatch,
  onOpenMatchPicker,
}: {
  disabled: boolean
  model: MatchableCatalogRow
  onClearMatch?: (model: MatchableCatalogRow) => Promise<void>
  onConfirmMatch?: (
    model: MatchableCatalogRow,
    matchId: string
  ) => Promise<void>
  onOpenMatchPicker?: (model: MatchableCatalogRow) => void
}) {
  const [confirmPending, setConfirmPending] = useState(false)
  const [clearPending, setClearPending] = useState(false)

  if (model.matched_model_id) {
    const isUnavailable = model.matched_entry == null
    return (
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        {isUnavailable ? (
          <span className="text-amber-600 dark:text-amber-400">
            Matched model unavailable ({model.matched_model_id}) · no price or
            inherited facts
          </span>
        ) : (
          <span>
            Matched:{" "}
            <span className="font-medium text-foreground">
              {getMatchCandidateLabel(model.matched_entry)}
            </span>{" "}
            · {formatMatchPricingSummary(model.matched_entry)}
          </span>
        )}
        {onOpenMatchPicker ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || clearPending}
            onClick={() => onOpenMatchPicker(model)}
            size="sm"
            type="button"
            variant="outline"
          >
            {isUnavailable ? "Choose match" : "Change match"}
          </Button>
        ) : null}
        {onClearMatch ? (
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

  if (model.suggested_match) {
    const suggestion = model.suggested_match
    return (
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>
          Suggested:{" "}
          <span className="font-medium text-foreground">
            {getMatchCandidateLabel(suggestion)}
          </span>{" "}
          · {formatMatchPricingSummary(suggestion)}
        </span>
        {onConfirmMatch ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || confirmPending}
            onClick={async () => {
              setConfirmPending(true)
              try {
                await onConfirmMatch(model, suggestion.match_id)
              } finally {
                setConfirmPending(false)
              }
            }}
            size="sm"
            type="button"
            variant="secondary"
          >
            {confirmPending ? (
              <Loader2 className="mr-1 size-3 animate-spin" />
            ) : null}
            Confirm
          </Button>
        ) : null}
        {onOpenMatchPicker ? (
          <Button
            className="h-6 px-2 text-xs"
            disabled={disabled || confirmPending}
            onClick={() => onOpenMatchPicker(model)}
            size="sm"
            type="button"
            variant="outline"
          >
            Choose
          </Button>
        ) : null}
      </div>
    )
  }

  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      <span>Unmatched · no price</span>
      {onOpenMatchPicker ? (
        <Button
          className="h-6 px-2 text-xs"
          disabled={disabled}
          onClick={() => onOpenMatchPicker(model)}
          size="sm"
          type="button"
          variant="outline"
        >
          Match model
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

/** Tool-picker-style dialog for confirming or clearing a bundled model match. */
export function ModelMatchPickerDialog({
  entry,
  open,
  onOpenChange,
  onConfirm,
  onClear,
}: ModelMatchPickerDialogProps) {
  const searchRef = useRef<HTMLInputElement>(null)
  const openerRef = useRef<HTMLElement | null>(null)

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && entry ? (
        <DialogContent
          aria-describedby={undefined}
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
          className="flex h-[min(86dvh,720px)] w-[min(94vw,960px)] max-w-none flex-col gap-0 overflow-hidden p-0 shadow-none [&>button]:hidden"
        >
          <DialogTitle className="sr-only">
            Match bundled catalog model
          </DialogTitle>
          <PickerBody
            entry={entry}
            onClear={onClear}
            onConfirm={onConfirm}
            onOpenChange={onOpenChange}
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
  onConfirm,
  onClear,
  searchRef,
}: {
  entry: MatchableCatalogRow
  onOpenChange: (open: boolean) => void
  onConfirm: (catalogId: string, matchId: string) => Promise<void>
  onClear: (catalogId: string) => Promise<void>
  searchRef: React.RefObject<HTMLInputElement>
}) {
  const [queryInput, setQueryInput] = useState("")
  const [debouncedQuery] = useDebounce(queryInput.trim(), 200)
  const [providerFilter, setProviderFilter] = useState(PROVIDER_ALL)
  const isStoredMatchUnavailable =
    entry.matched_model_id != null && entry.matched_entry == null
  const [selectedMatchId, setSelectedMatchId] = useState<string | null>(() => {
    if (entry.matched_entry) {
      return entry.matched_entry.match_id
    }
    if (entry.matched_model_id) {
      return null
    }
    return entry.suggested_match?.match_id ?? null
  })
  const [submitting, setSubmitting] = useState<"confirm" | "clear" | null>(null)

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
  const suggestedMatchId = entry.suggested_match?.match_id ?? null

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
    if (entry.matched_entry?.match_id === selectedMatchId) {
      return entry.matched_entry
    }
    if (entry.suggested_match?.match_id === selectedMatchId) {
      return entry.suggested_match
    }
    return null
  }, [entry.matched_entry, entry.suggested_match, selectedMatchId, suggestions])

  const isUnchangedMatch =
    selectedMatchId !== null && selectedMatchId === entry.matched_model_id
  const canConfirm =
    selectedMatchId !== null && !isUnchangedMatch && submitting === null

  async function handleConfirm() {
    if (!selectedMatchId || !canConfirm) {
      return
    }
    setSubmitting("confirm")
    try {
      await onConfirm(entry.id, selectedMatchId)
      onOpenChange(false)
    } finally {
      setSubmitting(null)
    }
  }

  async function handleClear() {
    if (!entry.matched_model_id || submitting !== null) {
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
    if (isStoredMatchUnavailable) {
      return `Stored match "${entry.matched_model_id}" is no longer available. Pick a replacement or clear it.`
    }
    return "Select a bundled model to confirm."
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
          Unable to load bundled model suggestions. Try closing and reopening
          this dialog.
        </div>
      )
    }
    if (visibleCandidates.length === 0) {
      return (
        <div className="flex flex-1 items-center justify-center px-6 text-center text-sm text-muted-foreground">
          {debouncedQuery
            ? `No bundled models matched "${debouncedQuery}".`
            : "No bundled model suggestions found. Search by model name or provider above."}
        </div>
      )
    }
    return (
      <div role="listbox" aria-label="Bundled model matches">
        {visibleCandidates.map((candidate) => {
          const isSelected = selectedMatchId === candidate.match_id
          const isCurrent = entry.matched_model_id === candidate.match_id
          const isSuggested =
            suggestedMatchId === candidate.match_id && !isCurrent
          const contextLabel = formatTokenCountShort(candidate.max_input_tokens)
          const outputLabel = formatTokenCountShort(candidate.max_output_tokens)
          const reasoningCount = candidate.reasoning_levels?.length ?? 0
          const metaParts = [
            candidate.provider_model_id ?? candidate.match_id,
            contextLabel ? `${contextLabel} ctx` : null,
            outputLabel ? `${outputLabel} out` : null,
            reasoningCount > 0 ? "Reasoning" : null,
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
                  {isCurrent ? (
                    <Badge variant="secondary" className="text-[11px]">
                      Current
                    </Badge>
                  ) : null}
                  {isSuggested ? (
                    <Badge variant="secondary" className="text-[11px]">
                      Suggested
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
      <div className="flex shrink-0 flex-col gap-1 border-b px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-sm font-medium">Match bundled model</p>
          <Badge variant="outline">{entry.model_name}</Badge>
          <Badge variant="secondary">{entry.model_provider}</Badge>
        </div>
        <p className="text-xs text-muted-foreground">
          Confirming a match applies that provider entry&apos;s per-token rates,
          fallback limits, and reasoning levels. Server-reported limits always
          take precedence.
        </p>
        {isStoredMatchUnavailable ? (
          <p className="text-xs text-amber-600 dark:text-amber-400">
            Previously matched entry ({entry.matched_model_id}) is no longer in
            the bundled catalog; this row currently has no price or inherited
            facts.
          </p>
        ) : null}
      </div>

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
          placeholder="Search bundled models or providers (for example Claude, DeepInfra, OpenRouter)..."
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

      <div className="flex shrink-0 flex-wrap items-center gap-2 border-t px-4 py-3 text-xs">
        <span className="min-w-0 flex-1 truncate text-muted-foreground">
          {getFooterSummary()}
        </span>
        {entry.matched_model_id ? (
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
            Clear match
          </Button>
        ) : null}
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={submitting !== null}
          onClick={() => onOpenChange(false)}
        >
          Cancel
        </Button>
        <Button
          type="button"
          size="sm"
          disabled={!canConfirm}
          onClick={() => {
            void handleConfirm()
          }}
        >
          {submitting === "confirm" ? (
            <Loader2 className="mr-1.5 size-3.5 animate-spin" />
          ) : null}
          Confirm match
        </Button>
      </div>
    </>
  )
}
