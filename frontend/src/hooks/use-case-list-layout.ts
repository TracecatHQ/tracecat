"use client"

import { useCallback, useEffect, useState } from "react"
import type { CaseListLayout } from "@/client"

const STORAGE_KEY = "cases-list-layout:v1"

/** The layout used when neither the user nor the workspace picked one. */
export const DEFAULT_CASE_LIST_LAYOUT: CaseListLayout = "minimal"

/** Narrow an unknown value to a known case list layout. */
export function isCaseListLayout(value: unknown): value is CaseListLayout {
  return value === "minimal" || value === "columns"
}

function getStorageKey(workspaceId: string): string {
  return `${workspaceId}:${STORAGE_KEY}`
}

function loadPersistedLayout(workspaceId: string): CaseListLayout | null {
  if (typeof window === "undefined") {
    return null
  }
  try {
    const stored = window.localStorage.getItem(getStorageKey(workspaceId))
    return isCaseListLayout(stored) ? stored : null
  } catch {
    return null
  }
}

function persistLayout(workspaceId: string, layout: CaseListLayout): void {
  try {
    window.localStorage.setItem(getStorageKey(workspaceId), layout)
  } catch {
    // Ignore storage errors
  }
}

/** The user's own case list layout, and how to change it. */
export interface PersonalCaseListLayout {
  layout: CaseListLayout
  setLayout: (layout: CaseListLayout) => void
}

/**
 * Track the user's own case list layout for a workspace.
 *
 * The choice is kept in this browser. Until the user picks one, the
 * workspace default applies, then Minimal.
 */
export function usePersonalCaseListLayout(
  workspaceId: string,
  workspaceDefault: CaseListLayout | null | undefined
): PersonalCaseListLayout {
  const [stored, setStored] = useState<{
    workspaceId: string
    layout: CaseListLayout | null
  }>({ workspaceId, layout: null })

  useEffect(() => {
    setStored({ workspaceId, layout: loadPersistedLayout(workspaceId) })
  }, [workspaceId])

  const storedLayout = stored.workspaceId === workspaceId ? stored.layout : null
  const fallback = isCaseListLayout(workspaceDefault)
    ? workspaceDefault
    : DEFAULT_CASE_LIST_LAYOUT

  const setLayout = useCallback(
    (layout: CaseListLayout) => {
      setStored({ workspaceId, layout })
      persistLayout(workspaceId, layout)
    },
    [workspaceId]
  )

  return { layout: storedLayout ?? fallback, setLayout }
}
