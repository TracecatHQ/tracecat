"use client"

import { type FormEvent, useId, useState } from "react"
import type {
  EvidenceLevel,
  HypothesisCardRead,
  HypothesisKind,
  MitreTactic,
} from "@/client"
import { MitreFields } from "@/components/cases/mitre-fields"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/use-toast"
import { useHypothesisCardMutations } from "@/hooks/use-hypothesis-cards"
import {
  EVIDENCE_LEVEL_LABELS,
  EVIDENCE_LEVELS,
  HYPOTHESIS_KIND_LABELS,
  isKeyOf,
} from "@/lib/triage"
import { useWorkspaceId } from "@/providers/workspace-id"

const SLUG_PATTERN = /^[a-z0-9][a-z0-9_-]*$/

interface CardDraft {
  slug: string
  title: string
  description: string
  kind: HypothesisKind
  mitreTactic: MitreTactic | null
  mitreTechnique: string | null
  level: EvidenceLevel
  logSource: string
  falsePositives: string
  reference: string
}

function draftFrom(card: HypothesisCardRead | null): CardDraft {
  return {
    slug: card?.slug ?? "",
    title: card?.title ?? "",
    description: card?.description ?? "",
    kind: card?.kind ?? "malicious",
    mitreTactic: card?.mitre_tactic ?? null,
    mitreTechnique: card?.mitre_technique ?? null,
    level: card?.level ?? "medium",
    logSource: card?.log_source ?? "",
    falsePositives: (card?.false_positives ?? []).join("\n"),
    reference: card?.reference ?? "",
  }
}

function slugify(title: string): string {
  return title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
}

/** Props for {@link HypothesisCardDialog}. */
export interface HypothesisCardDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** The custom card to edit. Omit to create a new one. */
  card?: HypothesisCardRead | null
}

/** Creates or edits a custom known hypothesis. */
export function HypothesisCardDialog({
  open,
  onOpenChange,
  card = null,
}: HypothesisCardDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent size="md">
        {open ? (
          <HypothesisCardForm
            key={card?.id ?? "new"}
            card={card}
            onDone={() => onOpenChange(false)}
          />
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

function HypothesisCardForm({
  card,
  onDone,
}: {
  card: HypothesisCardRead | null
  onDone: () => void
}) {
  const workspaceId = useWorkspaceId()
  const formId = useId()
  const { createCard, updateCard, isCreating, isUpdating } =
    useHypothesisCardMutations(workspaceId)
  const [draft, setDraft] = useState<CardDraft>(() => draftFrom(card))
  const [slugEdited, setSlugEdited] = useState(false)
  const [error, setError] = useState<string>()
  const isEdit = card !== null
  const isPending = isCreating || isUpdating

  function set<K extends keyof CardDraft>(key: K, value: CardDraft[K]) {
    setDraft((current) => ({ ...current, [key]: value }))
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const title = draft.title.trim()
    const slug = draft.slug.trim()
    if (!title) {
      setError("Enter a title.")
      return
    }
    if (!isEdit && !SLUG_PATTERN.test(slug)) {
      setError("The slug uses lowercase letters, numbers, and dashes.")
      return
    }
    setError(undefined)
    const fields = {
      title,
      description: draft.description.trim(),
      kind: draft.kind,
      mitre_tactic: draft.mitreTactic,
      mitre_technique: draft.mitreTechnique,
      level: draft.level,
      log_source: draft.logSource.trim() || null,
      false_positives: draft.falsePositives
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
      reference: draft.reference.trim() || null,
    }
    try {
      if (card) {
        await updateCard({ cardId: card.id, requestBody: fields })
        toast({ title: "Known hypothesis updated", description: title })
      } else {
        await createCard({ ...fields, slug })
        toast({ title: "Known hypothesis created", description: title })
      }
      onDone()
    } catch (submitError) {
      setError(
        submitError instanceof Error
          ? submitError.message
          : "Could not save the known hypothesis."
      )
    }
  }

  return (
    <>
      <DialogHeader>
        <DialogTitle>
          {isEdit ? "Edit known hypothesis" : "Create known hypothesis"}
        </DialogTitle>
        <DialogDescription>
          A known hypothesis tells the triage agent what to look for and how
          much the evidence weighs.
        </DialogDescription>
      </DialogHeader>
      <DialogBody>
        <form
          id={formId}
          className="flex flex-col gap-4"
          onSubmit={handleSubmit}
        >
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-title`} className="text-xs">
              Title
            </Label>
            <Input
              id={`${formId}-title`}
              value={draft.title}
              maxLength={255}
              onChange={(event) => {
                const title = event.target.value
                setDraft((current) => ({
                  ...current,
                  title,
                  slug: isEdit || slugEdited ? current.slug : slugify(title),
                }))
              }}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-slug`} className="text-xs">
              Slug
            </Label>
            <Input
              id={`${formId}-slug`}
              value={draft.slug}
              disabled={isEdit}
              className="font-mono text-xs"
              onChange={(event) => {
                setSlugEdited(true)
                set("slug", event.target.value)
              }}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-description`} className="text-xs">
              Description
            </Label>
            <Textarea
              id={`${formId}-description`}
              value={draft.description}
              rows={3}
              onChange={(event) => set("description", event.target.value)}
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="flex flex-col gap-1.5">
              <Label className="text-xs">Kind</Label>
              <Select
                value={draft.kind}
                onValueChange={(value) => {
                  if (isKeyOf(HYPOTHESIS_KIND_LABELS, value)) {
                    set("kind", value)
                  }
                }}
              >
                <SelectTrigger aria-label="Kind" className="h-8">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="malicious">Malicious</SelectItem>
                  <SelectItem value="benign">Benign</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="flex flex-col gap-1.5">
              <Label className="text-xs">Level</Label>
              <Select
                value={draft.level}
                onValueChange={(value) => {
                  if (isKeyOf(EVIDENCE_LEVEL_LABELS, value)) {
                    set("level", value)
                  }
                }}
              >
                <SelectTrigger aria-label="Level" className="h-8">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {EVIDENCE_LEVELS.map((level) => (
                    <SelectItem key={level} value={level}>
                      {EVIDENCE_LEVEL_LABELS[level]}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <MitreFields
            tactic={draft.mitreTactic}
            technique={draft.mitreTechnique}
            onChange={({ tactic, technique }) =>
              setDraft((current) => ({
                ...current,
                mitreTactic: tactic,
                mitreTechnique: technique,
              }))
            }
          />
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-log-source`} className="text-xs">
              Log source
            </Label>
            <Input
              id={`${formId}-log-source`}
              value={draft.logSource}
              onChange={(event) => set("logSource", event.target.value)}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-false-positives`} className="text-xs">
              False positives
            </Label>
            <Textarea
              id={`${formId}-false-positives`}
              value={draft.falsePositives}
              rows={3}
              placeholder="One per line"
              onChange={(event) => set("falsePositives", event.target.value)}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${formId}-reference`} className="text-xs">
              Reference
            </Label>
            <Input
              id={`${formId}-reference`}
              value={draft.reference}
              onChange={(event) => set("reference", event.target.value)}
            />
          </div>
          {error ? (
            <p role="alert" className="text-xs text-destructive">
              {error}
            </p>
          ) : null}
        </form>
      </DialogBody>
      <DialogFooter>
        <Button type="submit" form={formId} size="sm" disabled={isPending}>
          {isEdit ? "Save" : "Create"}
        </Button>
      </DialogFooter>
    </>
  )
}
