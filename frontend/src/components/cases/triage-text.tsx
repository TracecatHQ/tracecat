import { Fragment } from "react"

/**
 * A sentence the triage agent wrote. Agents mark names and commands with
 * backticks, which are shown as code; everything else stays plain text.
 */
export function TriageText({ text }: { text: string }) {
  const parts = text.split(/`([^`\n]+)`/)
  return (
    <>
      {parts.map((part, index) => {
        const key = `${index}:${part}`
        return index % 2 === 1 ? (
          <code
            key={key}
            className="break-words rounded-sm bg-muted px-1 py-0.5 font-mono text-[0.9em]"
          >
            {part}
          </code>
        ) : (
          <Fragment key={key}>{part}</Fragment>
        )
      })}
    </>
  )
}
