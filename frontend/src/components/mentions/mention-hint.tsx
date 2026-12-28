"use client"

import { Kbd } from "@/components/ui/kbd"
import type { MentionSourceState } from "@/hooks/use-mentions"

function getAtLabel(
  users: MentionSourceState,
  agents: MentionSourceState
): string | undefined {
  if (users === "unavailable") {
    return agents === "unavailable" ? undefined : "Mention agent"
  }
  return agents === "unavailable" ? "Mention person" : "Mention person or agent"
}

/**
 * Discoverability hint for the composer's mention triggers, shown only while
 * the textarea is focused and empty.
 *
 * A locked source still gets a row: the whole point of the lock state is that
 * an un-entitled org can find the feature before it can use it. Only a source
 * the surface never offers is omitted.
 */
export function MentionHint({
  show,
  users = "unavailable",
  agents,
  workflows,
}: {
  show: boolean
  /** Omit on surfaces where `@` only mentions agents. */
  users?: MentionSourceState
  agents: MentionSourceState
  workflows: MentionSourceState
}) {
  const showWorkflows = workflows !== "unavailable"
  const atLabel = getAtLabel(users, agents)
  if (!show || (!showWorkflows && !atLabel)) {
    return null
  }
  return (
    <div
      className="flex items-center gap-3 text-xs text-muted-foreground"
      data-testid="composer-hint"
    >
      {showWorkflows ? (
        <span className="flex items-center gap-1">
          <Kbd>/</Kbd>
          Run workflow
        </span>
      ) : null}
      {atLabel ? (
        <span className="flex items-center gap-1">
          <Kbd>@</Kbd>
          {atLabel}
        </span>
      ) : null}
    </div>
  )
}
