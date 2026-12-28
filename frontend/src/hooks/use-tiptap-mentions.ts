"use client"

import { TextSelection } from "@tiptap/pm/state"
import type { Editor } from "@tiptap/react"
import { useCallback, useEffect, useMemo, useState } from "react"
import {
  type MentionSourceConfig,
  type MentionSourceState,
  type MentionSuggestion,
  resolveTriggerState,
  useMentionSuggestions,
} from "@/hooks/use-mentions"
import {
  getMentionToken,
  type MentionKind,
  mentionDisplayText,
} from "@/lib/mentions"
import type { CaretCoordinates } from "@/lib/textarea-caret"
import {
  buildAgentMentionHref,
  buildUserMentionHref,
  buildWorkflowMentionHref,
  type CommentMentionLinkRange,
  commentMentionLeafText,
  expandCommentMentionDeletionRange,
  findCommentMentionLinkRanges,
  nodeAllowsCommentMention,
  serializeTiptapComment,
  WORKFLOW_MENTION_URI_SCHEME,
} from "@/lib/tiptap-comment-mentions"

interface TiptapMentionSession {
  from: number
  to: number
  query: string
  kind: MentionKind
  activeIndex: number
  caret: CaretCoordinates
}

interface UseTiptapMentionsOptions {
  editor: Editor | null
  workspaceId: string
  users?: MentionSourceConfig
  agents?: MentionSourceConfig
  workflows?: MentionSourceConfig
}

/** Mention behavior exposed to a TipTap comment composer. */
export interface TiptapMentions {
  users: MentionSourceState
  agents: MentionSourceState
  workflows: MentionSourceState
  isOpen: boolean
  locked: boolean
  agentsLocked: boolean
  /** Which copy the popover shows; `user` when `@` also lists people. */
  kind: MentionKind | undefined
  sections: ReturnType<typeof useMentionSuggestions>["sections"]
  itemCount: number
  activeIndex: number
  caret: CaretCoordinates | undefined
  isLoading: boolean
  hasError: boolean
  selectSuggestion: (suggestion: MentionSuggestion) => void
  dismiss: () => void
  handleKeyDown: (event: KeyboardEvent) => boolean
  serialize: (markdown: string) => ReturnType<typeof serializeTiptapComment>
  reset: () => void
}

function measureCaret(editor: Editor, pos: number): CaretCoordinates {
  const caret = editor.view.coordsAtPos(pos)
  const wrapper = editor.view.dom.closest(".simple-editor-wrapper")
  const wrapperRect = (wrapper ?? editor.view.dom).getBoundingClientRect()
  return {
    top: caret.top - wrapperRect.top,
    left: caret.left - wrapperRect.left,
    height: Math.max(caret.bottom - caret.top, 1),
  }
}

/** Locate a document link in its Markdown serialization without matching literals. */
function findMentionMarkdownOffset(
  editor: Editor,
  mention: CommentMentionLinkRange
): number | undefined {
  const linkMarkType = editor.schema.marks.link
  const mentionNode = editor.state.doc.nodeAt(mention.from)
  const linkMark = mentionNode?.marks.find((mark) => mark.type === linkMarkType)
  if (!editor.markdown || !linkMarkType || !linkMark || !mentionNode?.isText) {
    return undefined
  }

  const sentinelId = crypto.randomUUID()
  const sentinelText = `tracecatworkflow${sentinelId.replaceAll("-", "")}`
  const sentinelHref = `https://tracecat.invalid/${sentinelId}`
  const sentinelMarks = mentionNode.marks.map((mark) =>
    mark.type === linkMarkType
      ? linkMarkType.create({ ...mark.attrs, href: sentinelHref })
      : mark
  )
  const transaction = editor.state.tr.replaceWith(
    mention.from,
    mention.to,
    editor.schema.text(sentinelText, sentinelMarks)
  )
  const sentinelMarkdown = editor.markdown.serialize(transaction.doc.toJSON())
  const markerOffset = sentinelMarkdown.indexOf(
    `[${sentinelText}](${sentinelHref})`
  )
  if (markerOffset === -1) {
    return undefined
  }
  return markerOffset
}

function buildMentionHref({ kind, id }: MentionSuggestion): string {
  switch (kind) {
    case "agent":
      return buildAgentMentionHref(id)
    case "user":
      return buildUserMentionHref(id)
    case "workflow":
      return buildWorkflowMentionHref(id)
  }
}

function deleteMentionBeforeCaret(editor: Editor): boolean {
  const { selection, doc } = editor.state
  if (!selection.empty) {
    return false
  }
  const range = findCommentMentionLinkRanges(doc).find(
    (candidate) => candidate.to === selection.from
  )
  if (!range) {
    return false
  }
  let transaction = editor.state.tr.delete(range.from, range.to)
  transaction = transaction.setSelection(
    TextSelection.create(transaction.doc, range.from)
  )
  editor.view.dispatch(transaction)
  editor.view.focus()
  return true
}

/**
 * TipTap-native adapter for people, agent and workflow comment mentions.
 *
 * Selected people and agents are link marks whose Markdown is the persisted
 * `mention://user/...` or `mention://agent/...` token. Selected workflows use a transient link scheme
 * that is removed by `serialize` and returned as the API's `workflow_id`.
 */
export function useTiptapMentions({
  editor,
  workspaceId,
  users: usersConfig,
  agents: agentsConfig,
  workflows: workflowsConfig,
}: UseTiptapMentionsOptions): TiptapMentions {
  const [session, setSession] = useState<TiptapMentionSession | undefined>()
  const {
    users,
    agents,
    workflows,
    sections,
    locked,
    agentsLocked,
    isLoading,
    hasError,
  } = useMentionSuggestions({
    workspaceId,
    activeMention: session,
    users: usersConfig,
    agents: agentsConfig,
    workflows: workflowsConfig,
  })
  const items = useMemo(
    () => sections.flatMap((section) => section.items),
    [sections]
  )
  const activeIndex = session
    ? Math.min(session.activeIndex, Math.max(items.length - 1, 0))
    : 0
  const abandoned =
    session !== undefined &&
    !locked &&
    !hasError &&
    !isLoading &&
    /\s/.test(session.query) &&
    items.length === 0
  const isOpen = session !== undefined && !abandoned

  const dismiss = useCallback(() => setSession(undefined), [])

  const syncSession = useCallback(() => {
    if (!editor?.isFocused || !editor.state.selection.empty) {
      setSession(undefined)
      return
    }
    const { $from } = editor.state.selection
    const linkMark = editor.state.schema.marks.link
    if (
      !$from.parent.isTextblock ||
      !nodeAllowsCommentMention($from.parent, linkMark)
    ) {
      setSession(undefined)
      return
    }
    const text = $from.parent.textBetween(
      0,
      $from.parentOffset,
      "\n",
      commentMentionLeafText
    )
    const token = getMentionToken(text, text.length)
    if (!token) {
      setSession(undefined)
      return
    }
    const from = $from.start() + token.start
    const to = $from.start() + token.end
    const isInsideBoundMention = findCommentMentionLinkRanges(
      editor.state.doc
    ).some((range) => from >= range.from && from < range.to)
    const triggerState = resolveTriggerState(token.kind, {
      users,
      agents,
      workflows,
    })
    if (isInsideBoundMention || triggerState === "unavailable") {
      setSession(undefined)
      return
    }
    setSession((current) => ({
      from,
      to,
      query: token.query,
      kind: token.kind,
      activeIndex: current?.from === from ? current.activeIndex : 0,
      caret:
        current?.from === from ? current.caret : measureCaret(editor, from),
    }))
  }, [agents, editor, users, workflows])

  useEffect(() => {
    if (!editor) {
      setSession(undefined)
      return
    }
    const handleChange = () => syncSession()
    const handleBlur = () => setSession(undefined)
    editor.on("update", handleChange)
    editor.on("selectionUpdate", handleChange)
    editor.on("focus", handleChange)
    editor.on("blur", handleBlur)
    syncSession()
    return () => {
      editor.off("update", handleChange)
      editor.off("selectionUpdate", handleChange)
      editor.off("focus", handleChange)
      editor.off("blur", handleBlur)
    }
  }, [editor, syncSession])

  const selectSuggestion = useCallback(
    (suggestion: MentionSuggestion) => {
      if (!editor || !session) {
        return
      }
      const link = editor.state.schema.marks.link
      if (!link) {
        return
      }
      let transaction = editor.state.tr
      if (suggestion.kind === "workflow") {
        const existing = findCommentMentionLinkRanges(editor.state.doc)
          .filter((range) => range.href.startsWith(WORKFLOW_MENTION_URI_SCHEME))
          .map((range) =>
            expandCommentMentionDeletionRange(editor.state.doc, range)
          )
          .reverse()
        for (const range of existing) {
          transaction = transaction.delete(range.from, range.to)
        }
      }
      const from = transaction.mapping.map(session.from)
      const to = transaction.mapping.map(session.to)
      const href = buildMentionHref(suggestion)
      const display = mentionDisplayText(suggestion.kind, suggestion.label)
      const mentionText = editor.state.schema.text(display, [
        link.create({ href }),
      ])
      transaction = transaction.replaceWith(from, to, mentionText)
      const cursor = from + mentionText.nodeSize
      transaction = transaction
        // Insert a genuinely unmarked spacer. `insertText` inherits the link
        // mark at the mention boundary and would serialize the label as
        // `[@Agent ](...)`, changing the existing wire token.
        .insert(cursor, editor.state.schema.text(" "))
        .setSelection(TextSelection.create(transaction.doc, cursor + 1))
        .setStoredMarks([])
      setSession(undefined)
      editor.view.dispatch(transaction)
      editor.view.focus()
    },
    [editor, session]
  )

  const handleKeyDown = useCallback(
    (event: KeyboardEvent): boolean => {
      if (event.isComposing) {
        return false
      }
      if (isOpen) {
        if (event.key === "Escape") {
          event.preventDefault()
          setSession(undefined)
          return true
        }
        if (items.length > 0) {
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault()
            const step = event.key === "ArrowDown" ? 1 : items.length - 1
            setSession((current) =>
              current
                ? {
                    ...current,
                    activeIndex: (activeIndex + step) % items.length,
                  }
                : current
            )
            return true
          }
          if (
            event.key === "Enter" ||
            (event.key === "Tab" && !event.shiftKey)
          ) {
            event.preventDefault()
            const selected = items[activeIndex]
            if (selected) {
              selectSuggestion(selected)
            }
            return true
          }
        }
      }
      if (event.key === "Backspace" && editor) {
        if (deleteMentionBeforeCaret(editor)) {
          event.preventDefault()
          return true
        }
      }
      return false
    },
    [activeIndex, editor, isOpen, items, selectSuggestion]
  )

  const serialize = useCallback(
    (markdown: string) => {
      const workflowMentions = editor
        ? findCommentMentionLinkRanges(editor.state.doc)
            .filter((range) =>
              range.href.startsWith(WORKFLOW_MENTION_URI_SCHEME)
            )
            .map((range) => ({
              ...range,
              markdownOffset: findMentionMarkdownOffset(editor, range),
            }))
        : []
      return serializeTiptapComment(markdown, workflowMentions)
    },
    [editor]
  )

  const listsPeople = session?.kind === "agent" && users === "enabled"

  return {
    users,
    agents,
    workflows,
    isOpen,
    locked,
    agentsLocked,
    kind: listsPeople ? "user" : session?.kind,
    sections,
    itemCount: items.length,
    activeIndex,
    caret: session?.caret,
    isLoading,
    hasError,
    selectSuggestion,
    dismiss,
    handleKeyDown,
    serialize,
    reset: dismiss,
  }
}
