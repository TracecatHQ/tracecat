"use client"

import { TriangleAlertIcon } from "lucide-react"
import Link from "next/link"
import type { ReactNode } from "react"
import type { KnowledgeEntryRead } from "@/client"
import { Response } from "@/components/ai-elements/response"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { KnowledgeAttackBadges } from "@/components/cases/knowledge-attack-badges"
import { KnowledgeEntryIcon } from "@/components/cases/knowledge-entry-icon"
import { KnowledgeSignalLabel } from "@/components/cases/knowledge-signal"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import { useKnowledgeEntryCases } from "@/hooks/use-knowledge"
import {
  entitiesByType,
  KNOWLEDGE_ENTITY_TYPES,
  KNOWLEDGE_KIND_LABELS,
  KNOWLEDGE_LEVEL_LABELS,
  KNOWLEDGE_SOURCE_LABELS,
} from "@/lib/knowledge"
import { EMPTY_VALUE, formatInjectionSignal } from "@/lib/triage"
import { useWorkspaceId } from "@/providers/workspace-id"

const MAX_CASES = 10

/** The reference as a URL when it is a plain web link, otherwise null. */
function webLink(reference: string): string | null {
  try {
    const url = new URL(reference)
    return url.protocol === "https:" || url.protocol === "http:"
      ? url.href
      : null
  } catch {
    return null
  }
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[104px_minmax(0,1fr)] gap-3 py-1.5 text-xs">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </div>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-1.5">
      <h3 className="text-xs font-medium">{title}</h3>
      {children}
    </section>
  )
}

/** Props for {@link KnowledgeEntryDrawer}. */
export interface KnowledgeEntryDrawerProps {
  entry: KnowledgeEntryRead | null
  onOpenChange: (open: boolean) => void
  onEdit: (entry: KnowledgeEntryRead) => void
  onDelete: (entry: KnowledgeEntryRead) => void
}

/**
 * Right-side drawer with everything an entry says: when it applies, its text,
 * what to rule out, and the cases whose triage followed it.
 */
export function KnowledgeEntryDrawer({
  entry,
  onOpenChange,
  onEdit,
  onDelete,
}: KnowledgeEntryDrawerProps) {
  return (
    <Sheet open={entry !== null} onOpenChange={onOpenChange}>
      <SheetContent className="flex w-[min(36rem,100vw)] flex-col gap-5 overflow-y-auto sm:max-w-none">
        {entry ? (
          <KnowledgeEntryDetails
            entry={entry}
            onEdit={onEdit}
            onDelete={onDelete}
          />
        ) : null}
      </SheetContent>
    </Sheet>
  )
}

function KnowledgeEntryDetails({
  entry,
  onEdit,
  onDelete,
}: {
  entry: KnowledgeEntryRead
  onEdit: (entry: KnowledgeEntryRead) => void
  onDelete: (entry: KnowledgeEntryRead) => void
}) {
  const canUpdate = useScopeCheck("knowledge:update")
  const canDelete = useScopeCheck("knowledge:delete")
  const isCustom = entry.source === "custom"
  const alternatives = entry.alternatives ?? []
  const warnings = entry.warnings ?? []
  const link = entry.reference ? webLink(entry.reference) : null
  return (
    <>
      <SheetHeader>
        <div className="flex items-start gap-3 pr-6">
          <KnowledgeEntryIcon entry={entry} className="size-8" />
          <div className="flex min-w-0 flex-col gap-0.5">
            <SheetTitle className="text-base leading-6">
              {entry.title}
            </SheetTitle>
            <SheetDescription className="truncate font-mono text-xs">
              {entry.slug}
            </SheetDescription>
          </div>
        </div>
      </SheetHeader>
      <div className="flex flex-wrap gap-1">
        <Badge variant="outline" className="font-normal">
          {KNOWLEDGE_KIND_LABELS[entry.kind]}
        </Badge>
        <Badge variant="outline" className="font-normal">
          <KnowledgeSignalLabel signal={entry.signal} />
        </Badge>
        {[
          KNOWLEDGE_SOURCE_LABELS[entry.source],
          ...(entry.level ? [KNOWLEDGE_LEVEL_LABELS[entry.level]] : []),
          ...(entry.status === "archived" ? ["Archived"] : []),
        ].map((label) => (
          <Badge key={label} variant="outline" className="font-normal">
            {label}
          </Badge>
        ))}
      </div>
      {isCustom && warnings.length > 0 ? (
        <KnowledgeWarnings warnings={warnings} />
      ) : null}
      <Applicability entry={entry} />
      <Section title="What it says">
        {entry.body ? (
          <Response className="h-auto text-sm [&_:is(h1,h2,h3,h4)]:mb-1 [&_:is(h1,h2,h3,h4)]:mt-3 [&_:is(h1,h2,h3,h4)]:text-sm [&_:is(h1,h2,h3,h4)]:font-medium">
            {entry.body}
          </Response>
        ) : (
          <p className="text-xs text-muted-foreground">No text.</p>
        )}
      </Section>
      {alternatives.length > 0 ? (
        <Section title="Alternatives to rule out">
          <ul className="list-disc space-y-1 pl-4 text-sm">
            {alternatives.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </Section>
      ) : null}
      {entry.reference ? (
        <Section title="Reference">
          {link ? (
            <a
              href={link}
              target="_blank"
              rel="noopener noreferrer"
              className="break-all text-xs underline underline-offset-2"
            >
              {entry.reference}
            </a>
          ) : (
            <p className="break-words text-xs">{entry.reference}</p>
          )}
        </Section>
      ) : null}
      <EntryCases entry={entry} />
      {isCustom && (canUpdate || canDelete) ? (
        <div className="flex flex-wrap gap-2">
          {canUpdate ? (
            <Button size="sm" variant="outline" onClick={() => onEdit(entry)}>
              Edit
            </Button>
          ) : null}
          {canDelete ? (
            <Button
              size="sm"
              variant="outline"
              className="text-destructive hover:text-destructive"
              onClick={() => onDelete(entry)}
            >
              Delete
            </Button>
          ) : null}
        </div>
      ) : null}
      {isCustom ? null : (
        <p className="text-xs text-muted-foreground">
          Built-in entries are read-only.
        </p>
      )}
    </>
  )
}

/** What makes the entry come up in a search, and until when. */
function Applicability({ entry }: { entry: KnowledgeEntryRead }) {
  const entities = entry.entities ?? []
  const attack = entry.classification?.attack ?? []
  const defend = entry.classification?.d3fend ?? []
  const cve = entry.classification?.cve ?? []
  return (
    <Section title="When it applies">
      <dl className="divide-y">
        <Field label="Entities">
          {entities.length > 0 ? (
            <ul className="flex flex-col gap-1">
              {entitiesByType(entities).map(([type, values]) => (
                <li
                  key={type}
                  className="grid grid-cols-[88px_minmax(0,1fr)] gap-2"
                >
                  <span className="text-muted-foreground">
                    {KNOWLEDGE_ENTITY_TYPES[type].label}
                  </span>
                  <span className="flex flex-col gap-0.5">
                    {values.map((value) => (
                      <span
                        key={value}
                        className="break-all font-mono text-[11px] leading-4"
                      >
                        {value}
                      </span>
                    ))}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            "Found by its text only"
          )}
        </Field>
        <Field label="Log source">{entry.log_source || EMPTY_VALUE}</Field>
        <Field label="ATT&CK">
          {attack.length > 0 ? (
            <KnowledgeAttackBadges ids={attack} showNames />
          ) : (
            EMPTY_VALUE
          )}
        </Field>
        {defend.length > 0 ? (
          <Field label="D3FEND">
            <span className="font-mono">{defend.join(", ")}</span>
          </Field>
        ) : null}
        {cve.length > 0 ? (
          <Field label="CVE">
            <span className="font-mono">{cve.join(", ")}</span>
          </Field>
        ) : null}
        <Field label="Valid until">
          <ValidUntil entry={entry} />
        </Field>
      </dl>
    </Section>
  )
}

function ValidUntil({ entry }: { entry: KnowledgeEntryRead }) {
  if (!entry.valid_until) {
    return "No end date"
  }
  const date = new Date(entry.valid_until).toLocaleString()
  return entry.expired ? (
    <span className="text-amber-700 dark:text-amber-300">
      Expired {date}. Triage only uses it for earlier cases.
    </span>
  ) : (
    date
  )
}

function EntryCases({ entry }: { entry: KnowledgeEntryRead }) {
  const workspaceId = useWorkspaceId()
  const canViewCases = useScopeCheck("case:read") === true
  const isUsed = (entry.usage_count ?? 0) > 0
  const { casesPage, casesIsLoading, casesError } = useKnowledgeEntryCases({
    workspaceId,
    entryId: entry.id,
    limit: MAX_CASES,
    enabled: canViewCases && isUsed,
  })
  if (!canViewCases) {
    return null
  }
  const cases = casesPage?.items ?? []
  let content: ReactNode
  if (!isUsed) {
    content = (
      <p className="text-xs text-muted-foreground">
        No hypothesis has followed this entry yet.
      </p>
    )
  } else if (casesIsLoading) {
    content = <Skeleton className="h-8 w-full" />
  } else if (casesError) {
    content = (
      <p role="alert" className="text-xs text-muted-foreground">
        The cases could not be loaded.
      </p>
    )
  } else {
    content = (
      <>
        <ul className="flex flex-col">
          {cases.map((item) => (
            <li key={item.id}>
              <Link
                href={`/workspaces/${workspaceId}/cases/${item.id}?tab=hypotheses`}
                className="-mx-1.5 flex min-w-0 items-center gap-2 rounded-sm px-1.5 py-1 text-xs hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
              >
                <span className="shrink-0 tabular-nums text-muted-foreground">
                  {item.short_id}
                </span>
                <span className="truncate">{item.summary}</span>
              </Link>
            </li>
          ))}
        </ul>
        {casesPage?.next_cursor ? (
          <p className="text-xs text-muted-foreground">
            Showing the {MAX_CASES} newest.
          </p>
        ) : null}
      </>
    )
  }
  return <Section title="Cases that used it">{content}</Section>
}

/** Prompt-injection patterns the server found in an entry's text. */
export function KnowledgeWarnings({
  warnings,
}: {
  warnings: readonly string[]
}) {
  return (
    <div
      role="status"
      className="flex items-start gap-2 rounded-md border border-amber-400 p-3 text-xs dark:border-amber-500/50"
    >
      <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
      <p className="min-w-0">
        This text looks like a prompt injection (
        {warnings.map(formatInjectionSignal).join(", ")}). Agents still see it,
        marked as untrusted data. Reword it if that is not what you meant.
      </p>
    </div>
  )
}
