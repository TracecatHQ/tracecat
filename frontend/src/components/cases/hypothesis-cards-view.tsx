"use client"

import {
  ConeIcon,
  CrosshairIcon,
  LibraryIcon,
  PowerIcon,
  SignalIcon,
  SwordsIcon,
} from "lucide-react"
import { type ReactNode, useState } from "react"
import type {
  EvidenceLevel,
  HypothesisCardRead,
  HypothesisCardSource,
  MitreTactic,
} from "@/client"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import { HypothesisCardDialog } from "@/components/cases/hypothesis-card-dialog"
import { HypothesisCardDrawer } from "@/components/cases/hypothesis-card-drawer"
import { ConfirmDestructiveDialog } from "@/components/confirm-destructive-dialog"
import {
  ListCount,
  ListLimitSelect,
  ListPagination,
} from "@/components/dashboard/list-controls"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import { ListEmptyState } from "@/components/list-empty-state"
import { ListHeaderSearch } from "@/components/list-header-search"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import {
  PAGE_TABLE_CELL_GUTTER_CLASS,
  PageFilterBar,
  PageToolbar,
  TablePage,
} from "@/components/page-toolbar"
import { Badge } from "@/components/ui/badge"
import {
  RowMenu,
  RowMenuButton,
  RowMenuContent,
  RowMenuItem,
  RowMenuTarget,
} from "@/components/ui/row-menu"
import { Switch } from "@/components/ui/switch"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { toast } from "@/components/ui/use-toast"
import { ClearFiltersButton } from "@/components/views/saved-view-switcher"
import { useDebounce } from "@/hooks/use-debounce"
import {
  useHypothesisCardMutations,
  useHypothesisCards,
  useMitreCatalog,
} from "@/hooks/use-hypothesis-cards"
import {
  EVIDENCE_LEVEL_LABELS,
  EVIDENCE_LEVELS,
  HYPOTHESIS_KIND_LABELS,
  isKeyOf,
  MITRE_TACTIC_LABELS,
} from "@/lib/triage"
import { cn } from "@/lib/utils"
import { useWorkspaceId } from "@/providers/workspace-id"

const FILTER_ICON_CLASS = "size-3.5 text-muted-foreground"
const DEFAULT_LIMIT = 50

const LEVEL_OPTIONS: FilterOption<string>[] = EVIDENCE_LEVELS.map((level) => ({
  value: level,
  label: EVIDENCE_LEVEL_LABELS[level],
}))
const SOURCE_LABELS: Record<HypothesisCardSource, string> = {
  builtin: "Built-in",
  custom: "Custom",
}
const SOURCE_OPTIONS: FilterOption<string>[] = [
  { value: "builtin", label: "Built-in" },
  { value: "custom", label: "Custom" },
]
const ENABLED_OPTIONS: FilterOption<string>[] = [
  { value: "true", label: "Enabled" },
  { value: "false", label: "Disabled" },
]

/** The API takes one value per filter, so a picker keeps the newest choice. */
function newestChoice(next: string[], current: string | null): string | null {
  return next.find((value) => value !== current) ?? null
}

function noMode() {}

/**
 * The workspace's known hypotheses: built-in cards that can only be switched
 * on or off, and custom cards that can also be edited and deleted.
 */
export function HypothesisCardsView() {
  const workspaceId = useWorkspaceId()
  const [searchQuery, setSearchQuery] = useState("")
  const [debouncedSearch] = useDebounce(searchQuery, 300)
  const [tactic, setTactic] = useState<MitreTactic | null>(null)
  const [technique, setTechnique] = useState<string | null>(null)
  const [level, setLevel] = useState<EvidenceLevel | null>(null)
  const [source, setSource] = useState<HypothesisCardSource | null>(null)
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [limit, setLimit] = useState(DEFAULT_LIMIT)
  // Cursors of the pages before the current one, with the current page's last.
  const [cursors, setCursors] = useState<Array<string | null>>([null])
  const [editing, setEditing] = useState<HypothesisCardRead | null>(null)
  const [openCardId, setOpenCardId] = useState<string | null>(null)
  const [pendingDelete, setPendingDelete] = useState<HypothesisCardRead | null>(
    null
  )

  const cursor = cursors[cursors.length - 1] ?? null
  const { cardsPage, cardsIsLoading, cardsError } = useHypothesisCards({
    workspaceId,
    filters: {
      search: debouncedSearch,
      mitreTactic: tactic,
      mitreTechnique: technique,
      level,
      source,
      enabled,
    },
    limit,
    cursor,
  })
  const { mitreCatalog } = useMitreCatalog(workspaceId)
  const { updateCard, deleteCard, isDeleting } =
    useHypothesisCardMutations(workspaceId)

  const cards = cardsPage?.items ?? []
  const totalCards = cardsPage?.total ?? cards.length
  const techniqueNames = new Map(
    (mitreCatalog?.techniques ?? []).map((item) => [item.id, item.name])
  )
  const openCard = cards.find((card) => card.id === openCardId) ?? null
  const tacticOptions: FilterOption<string>[] = (
    mitreCatalog?.tactics ?? []
  ).map((item) => ({ value: item.key, label: item.name }))
  const techniqueOptions: FilterOption<string>[] = (
    mitreCatalog?.techniques ?? []
  )
    .filter((item) => tactic === null || item.tactics.includes(tactic))
    .map((item) => ({ value: item.id, label: `${item.id} ${item.name}` }))

  function resetPage() {
    setCursors([null])
  }

  const tacticValue = tactic ? [tactic] : []
  const techniqueValue = technique ? [technique] : []
  const levelValue = level ? [level] : []
  const sourceValue = source ? [source] : []
  let enabledValue: string[] = []
  if (enabled !== null) {
    enabledValue = [enabled ? "true" : "false"]
  }

  function changeTactic(next: string[]) {
    const value = newestChoice(next, tactic)
    setTactic(
      value !== null && isKeyOf(MITRE_TACTIC_LABELS, value) ? value : null
    )
    resetPage()
  }
  function changeTechnique(next: string[]) {
    setTechnique(newestChoice(next, technique))
    resetPage()
  }
  function changeLevel(next: string[]) {
    const value = newestChoice(next, level)
    setLevel(
      value !== null && isKeyOf(EVIDENCE_LEVEL_LABELS, value) ? value : null
    )
    resetPage()
  }
  function changeSource(next: string[]) {
    const value = newestChoice(next, source)
    setSource(value !== null && isKeyOf(SOURCE_LABELS, value) ? value : null)
    resetPage()
  }
  function changeEnabled(next: string[]) {
    const value = newestChoice(next, enabledValue[0] ?? null)
    setEnabled(value === null ? null : value === "true")
    resetPage()
  }
  function clearFilters() {
    setSearchQuery("")
    setTactic(null)
    setTechnique(null)
    setLevel(null)
    setSource(null)
    setEnabled(null)
    resetPage()
  }

  const filters = [
    {
      key: "tactic",
      label: "Tactic",
      noun: "tactics",
      icon: <SwordsIcon className={FILTER_ICON_CLASS} />,
      options: tacticOptions,
      value: tacticValue,
      onChange: changeTactic,
    },
    {
      key: "technique",
      label: "Technique",
      noun: "techniques",
      icon: <CrosshairIcon className={FILTER_ICON_CLASS} />,
      options: techniqueOptions,
      value: techniqueValue,
      onChange: changeTechnique,
    },
    {
      key: "level",
      label: "Level",
      noun: "levels",
      icon: <SignalIcon className={FILTER_ICON_CLASS} />,
      options: LEVEL_OPTIONS,
      value: levelValue,
      onChange: changeLevel,
    },
    {
      key: "source",
      label: "Source",
      noun: "sources",
      icon: <LibraryIcon className={FILTER_ICON_CLASS} />,
      options: SOURCE_OPTIONS,
      value: sourceValue,
      onChange: changeSource,
    },
    {
      key: "enabled",
      label: "Enabled",
      noun: "options",
      icon: <PowerIcon className={FILTER_ICON_CLASS} />,
      options: ENABLED_OPTIONS,
      value: enabledValue,
      onChange: changeEnabled,
    },
  ]
  const filterProperties: CaseFilterProperty[] = filters.map(
    ({ noun: _noun, ...filter }) => ({ kind: "multi", ...filter })
  )
  const hasFilterChips = filters.some((filter) => filter.value.length > 0)
  const hasFilters = searchQuery.trim() !== "" || hasFilterChips

  async function toggleEnabled(card: HypothesisCardRead, checked: boolean) {
    try {
      await updateCard({ cardId: card.id, requestBody: { enabled: checked } })
    } catch {
      toast({
        variant: "destructive",
        title: "Failed to update",
        description: "Please try again.",
      })
    }
  }

  async function setDecisive(card: HypothesisCardRead, decisive: boolean) {
    try {
      await updateCard({
        cardId: card.id,
        // Leaving decisive restores the shipped level, whatever level is sent.
        requestBody: { level: decisive ? "decisive" : "medium" },
      })
    } catch {
      toast({
        variant: "destructive",
        title: "Failed to update",
        description: "Please try again.",
      })
    }
  }

  async function confirmDelete() {
    if (!pendingDelete) {
      return
    }
    try {
      await deleteCard(pendingDelete.id)
      toast({
        title: "Known hypothesis deleted",
        description: pendingDelete.title,
      })
      setPendingDelete(null)
    } catch {
      toast({
        variant: "destructive",
        title: "Failed to delete",
        description: "Please try again.",
      })
    }
  }

  let content: ReactNode
  if (cardsIsLoading) {
    content = <CenteredSpinner />
  } else if (cardsError) {
    content = <AlertNotification level="error" message={cardsError.message} />
  } else if (cards.length === 0) {
    content = (
      <ListEmptyState
        icon={ConeIcon}
        title={
          hasFilters ? "No known hypotheses found" : "No known hypotheses yet"
        }
        description={
          hasFilters
            ? "No known hypotheses match your criteria."
            : "Create a known hypothesis to tell the triage agent what to look for."
        }
      />
    )
  } else {
    content = (
      <div className="min-h-0 flex-1 overflow-auto">
        <Table>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              {[
                "Title",
                "Kind",
                "Tactic",
                "Technique",
                "Level",
                "Source",
                "Enabled",
                "",
              ].map((label) => (
                <TableHead
                  key={label}
                  className={cn(
                    "h-9 text-xs font-medium",
                    PAGE_TABLE_CELL_GUTTER_CLASS
                  )}
                >
                  {label}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {cards.map((card) => (
              <HypothesisCardRow
                key={card.id}
                card={card}
                techniqueName={
                  card.mitre_technique
                    ? techniqueNames.get(card.mitre_technique)
                    : undefined
                }
                onOpen={(opened) => setOpenCardId(opened.id)}
                onToggle={toggleEnabled}
                onSetDecisive={setDecisive}
                onEdit={setEditing}
                onDelete={setPendingDelete}
              />
            ))}
          </TableBody>
        </Table>
      </div>
    )
  }

  return (
    <TablePage>
      <PageToolbar
        actions={
          <>
            <ListCount
              count={totalCards}
              label={totalCards === 1 ? "hypothesis" : "hypotheses"}
            />
            <ListPagination
              hasPreviousPage={cursors.length > 1}
              hasNextPage={Boolean(cardsPage?.next_cursor)}
              onPreviousPage={() =>
                setCursors((current) => current.slice(0, -1))
              }
              onNextPage={() => {
                const next = cardsPage?.next_cursor
                if (next) {
                  setCursors((current) => [...current, next])
                }
              }}
              isLoading={cardsIsLoading}
            />
          </>
        }
      >
        <ListHeaderSearch
          aria-label="Search known hypotheses"
          placeholder="Search known hypotheses..."
          value={searchQuery}
          onChange={(event) => {
            setSearchQuery(event.target.value)
            resetPage()
          }}
        />
      </PageToolbar>
      <PageFilterBar
        trailing={
          <>
            {hasFilters && <ClearFiltersButton onClick={clearFilters} />}
            <ListLimitSelect
              value={limit}
              onChange={(next) => {
                setLimit(next)
                resetPage()
              }}
            />
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Known hypothesis filters</legend>
          {filters.map((filter) =>
            filter.value.length > 0 ? (
              <CaseMultiFilterChip
                key={filter.key}
                label={filter.label}
                icon={filter.icon}
                noun={filter.noun}
                options={filter.options}
                value={filter.value}
                onChange={filter.onChange}
                mode="include"
                onModeChange={noMode}
                allowExclude={false}
              />
            ) : null
          )}
          <CaseAddFilterMenu
            properties={filterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>
      <div className="flex min-h-0 flex-1 flex-col">{content}</div>

      <HypothesisCardDrawer
        card={openCard}
        techniqueName={
          openCard?.mitre_technique
            ? techniqueNames.get(openCard.mitre_technique)
            : undefined
        }
        sourceLabel={openCard ? SOURCE_LABELS[openCard.source] : ""}
        onOpenChange={(open) => {
          if (!open) {
            setOpenCardId(null)
          }
        }}
        onToggle={toggleEnabled}
        onSetDecisive={setDecisive}
        onEdit={setEditing}
        onDelete={setPendingDelete}
      />
      <HypothesisCardDialog
        open={editing !== null}
        onOpenChange={(open) => {
          if (!open) {
            setEditing(null)
          }
        }}
        card={editing}
      />
      <ConfirmDestructiveDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPendingDelete(null)
          }
        }}
        confirmPhrase={pendingDelete?.slug ?? ""}
        identifier={{ label: "Slug", value: pendingDelete?.slug ?? "" }}
        title="Delete known hypothesis"
        description={`${pendingDelete?.title ?? "This known hypothesis"} will be deleted. Hypotheses already linked to it keep their evidence.`}
        isPending={isDeleting}
        onConfirm={confirmDelete}
      />
    </TablePage>
  )
}

function HypothesisCardRow({
  card,
  techniqueName,
  onOpen,
  onToggle,
  onSetDecisive,
  onEdit,
  onDelete,
}: {
  card: HypothesisCardRead
  techniqueName: string | undefined
  onOpen: (card: HypothesisCardRead) => void
  onToggle: (card: HypothesisCardRead, checked: boolean) => void
  onSetDecisive: (card: HypothesisCardRead, decisive: boolean) => void
  onEdit: (card: HypothesisCardRead) => void
  onDelete: (card: HypothesisCardRead) => void
}) {
  const isCustom = card.source === "custom"
  const isDecisive = card.level === "decisive"
  const cellClass = cn("py-2 text-xs", PAGE_TABLE_CELL_GUTTER_CLASS)
  return (
    <RowMenuTarget>
      <TableRow
        tabIndex={0}
        aria-label={`Open details for ${card.title}`}
        className={cn(
          "cursor-pointer focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
          !card.enabled && "text-muted-foreground"
        )}
        onClick={() => onOpen(card)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && event.target === event.currentTarget) {
            onOpen(card)
          }
        }}
      >
        <TableCell className={cn(cellClass, "max-w-[360px]")}>
          <div className="truncate font-medium">{card.title}</div>
        </TableCell>
        <TableCell className={cellClass}>
          {HYPOTHESIS_KIND_LABELS[card.kind ?? "malicious"]}
        </TableCell>
        <TableCell className={cellClass}>
          {card.mitre_tactic ? MITRE_TACTIC_LABELS[card.mitre_tactic] : "-"}
        </TableCell>
        <TableCell className={cellClass}>
          {card.mitre_technique ? (
            <span title={techniqueName}>
              <span className="font-mono">{card.mitre_technique}</span>
              {techniqueName ? ` ${techniqueName}` : null}
            </span>
          ) : (
            "-"
          )}
        </TableCell>
        <TableCell className={cellClass}>
          {EVIDENCE_LEVEL_LABELS[card.level ?? "medium"]}
        </TableCell>
        <TableCell className={cellClass}>
          <Badge variant="outline" className="font-normal">
            {SOURCE_LABELS[card.source]}
          </Badge>
        </TableCell>
        <TableCell
          className={cellClass}
          onClick={(event) => event.stopPropagation()}
        >
          <Switch
            aria-label={`Enable ${card.title}`}
            checked={card.enabled ?? true}
            onCheckedChange={(checked) => onToggle(card, checked)}
          />
        </TableCell>
        <TableCell
          className={cn(cellClass, "w-10 text-right")}
          onClick={(event) => event.stopPropagation()}
        >
          <RowMenu>
            <RowMenuButton label={`Open menu for ${card.title}`} />
            <RowMenuContent>
              {isCustom ? (
                <>
                  <RowMenuItem onSelect={() => onEdit(card)}>Edit</RowMenuItem>
                  <RowMenuItem
                    className="text-destructive focus:text-destructive"
                    onSelect={() => onDelete(card)}
                  >
                    Delete
                  </RowMenuItem>
                </>
              ) : (
                <RowMenuItem onSelect={() => onSetDecisive(card, !isDecisive)}>
                  {isDecisive ? "Remove decisive level" : "Mark as decisive"}
                </RowMenuItem>
              )}
            </RowMenuContent>
          </RowMenu>
        </TableCell>
      </TableRow>
    </RowMenuTarget>
  )
}
