import { useEffect } from "react"

/** Separates the parts of a contextual browser tab title, as in Linear. */
export const DOCUMENT_TITLE_SEPARATOR = " › "

/**
 * Joins the non-empty parts of a contextual tab title, broadest first,
 * e.g. `formatDocumentTitle("Workflows", "Detections")` gives
 * "Workflows › Detections".
 */
export function formatDocumentTitle(
  ...parts: Array<string | null | undefined>
): string {
  return parts
    .map((part) => part?.trim())
    .filter((part): part is string => Boolean(part))
    .join(DOCUMENT_TITLE_SEPARATOR)
}

/** Formats a case's tab title the way Linear titles an issue tab. */
export function formatCaseDocumentTitle(caseData: {
  short_id: string
  summary?: string | null
}): string {
  const summary = caseData.summary?.trim()
  return summary ? `${caseData.short_id} ${summary}` : caseData.short_id
}

type TitleClaim = { title: string }

// The most recently mounted claim owns the tab title.
const claims: TitleClaim[] = []
// `document.title` strips and collapses ASCII whitespace when read.
const TITLE_WHITESPACE = /[\t\n\f\r ]+/g
let headObserver: MutationObserver | null = null

function applyTitle() {
  const claim = claims.at(-1)
  if (claim && document.title !== claim.title) {
    document.title = claim.title
  }
}

/**
 * Sets the browser tab title while the calling component is mounted.
 *
 * Next.js rewrites `<title>` from route metadata after client navigations,
 * which would otherwise replace a title set from fetched data, so the claimed
 * title is reapplied whenever `<head>` changes. Pass `null` or `undefined`
 * (e.g. while data loads) to leave the current title alone.
 */
export function useDocumentTitle(title: string | null | undefined) {
  useEffect(() => {
    // Store the title as the browser reads it back, or `applyTitle` would
    // rewrite it on every `<head>` mutation it causes.
    const normalizedTitle = title?.replace(TITLE_WHITESPACE, " ").trim()
    if (!normalizedTitle || typeof document === "undefined") {
      return
    }
    const claim: TitleClaim = { title: normalizedTitle }
    claims.push(claim)
    if (!headObserver && typeof MutationObserver !== "undefined") {
      headObserver = new MutationObserver(applyTitle)
      headObserver.observe(document.head, {
        childList: true,
        subtree: true,
        characterData: true,
      })
    }
    applyTitle()
    return () => {
      const index = claims.indexOf(claim)
      if (index !== -1) {
        claims.splice(index, 1)
      }
      if (claims.length === 0) {
        headObserver?.disconnect()
        headObserver = null
      } else {
        applyTitle()
      }
    }
  }, [title])
}
