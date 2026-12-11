"use client"

import type { Editor } from "@tiptap/react"
import { MinusIcon } from "lucide-react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import type { CaseTaskPreviewItem } from "@/components/cases/case-task-preview-list"
import { CaseTaskPreviewList } from "@/components/cases/case-task-preview-list"
import { CaseTaskProgressRing } from "@/components/cases/case-task-progress-ring"
import {
  HoverCard,
  HoverCardContent,
  HoverCardTrigger,
} from "@/components/ui/hover-card"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  buildDescriptionOutline,
  type DescriptionOutlineEntry,
  flattenDescriptionOutline,
} from "@/lib/cases/description-outline"
import { cn } from "@/lib/utils"

/** Distance (px) below the scroll viewport's top at which a heading becomes active. */
const ACTIVE_HEADING_OFFSET = 96

/**
 * Indent (px) per nesting level in the outline: the icon slot plus its gap, so
 * a child's icon lines up under its parent's text.
 */
const OUTLINE_INDENT_PX = 22

/** Outline row as rendered: no document positions, so it stays stable while typing. */
export interface CaseDescriptionOutlineItem {
  text: string
  depth: number
  tasks: { text: string; checked: boolean }[]
}

function toOutlineItems(
  entries: DescriptionOutlineEntry[],
  depth = 0
): CaseDescriptionOutlineItem[] {
  return entries.flatMap((entry) => [
    {
      text: entry.text,
      depth,
      tasks: entry.tasks.map(({ text, checked }) => ({ text, checked })),
    },
    ...toOutlineItems(entry.children, depth + 1),
  ])
}

function readOutlineItems(editor: Editor): CaseDescriptionOutlineItem[] {
  return toOutlineItems(buildDescriptionOutline(editor.state.doc))
}

/** Heading elements in document order, matching {@link readOutlineItems}. */
function readHeadingElements(editor: Editor): (HTMLElement | null)[] {
  if (editor.isDestroyed) {
    return []
  }
  return flattenDescriptionOutline(
    buildDescriptionOutline(editor.state.doc)
  ).map((entry) => {
    const dom = editor.view.nodeDOM(entry.pos)
    return dom instanceof HTMLElement ? dom : null
  })
}

/**
 * Tracks the description editor's heading outline. Only re-renders when the
 * outline itself changes (heading text, nesting, or checklist state), not on
 * every keystroke elsewhere in the document.
 */
export function useCaseDescriptionOutline(
  editor: Editor | null
): CaseDescriptionOutlineItem[] {
  const [items, setItems] = useState<CaseDescriptionOutlineItem[]>([])

  useEffect(() => {
    if (!editor || editor.isDestroyed) {
      setItems([])
      return
    }
    let signature = ""
    function update(currentEditor: Editor) {
      const next = readOutlineItems(currentEditor)
      const nextSignature = JSON.stringify(next)
      if (nextSignature !== signature) {
        signature = nextSignature
        setItems(next)
      }
    }
    update(editor)
    function handleTransaction({
      editor: currentEditor,
      transaction,
    }: {
      editor: Editor
      transaction: { docChanged: boolean }
    }) {
      if (transaction.docChanged) {
        update(currentEditor)
      }
    }
    editor.on("transaction", handleTransaction)
    return () => {
      editor.off("transaction", handleTransaction)
    }
  }, [editor])

  return items
}

function findScrollViewport(editor: Editor): HTMLElement | null {
  if (editor.isDestroyed) {
    return null
  }
  return editor.view.dom.closest<HTMLElement>(
    "[data-radix-scroll-area-viewport]"
  )
}

/**
 * Scrolls only the description's own viewport. `scrollIntoView` would also
 * scroll overflow-hidden ancestors and push the case header off screen.
 */
function scrollHeadingIntoView(editor: Editor, element: HTMLElement) {
  const viewport = findScrollViewport(editor)
  if (!viewport) {
    element.scrollIntoView({ behavior: "smooth", block: "start" })
    return
  }
  const margin = Number.parseFloat(getComputedStyle(element).scrollMarginTop)
  const top =
    viewport.scrollTop +
    element.getBoundingClientRect().top -
    viewport.getBoundingClientRect().top -
    (Number.isFinite(margin) ? margin : 0)
  viewport.scrollTo({ top: Math.max(0, top), behavior: "smooth" })
}

/**
 * Index of the heading the reader is in: the last one scrolled past the top
 * of the viewport, or at the bottom of the scroll, the last one on screen.
 * A heading picked from the outline stays active until the reader scrolls
 * themselves, since headings near the end can't reach the top.
 */
function useActiveHeading(
  editor: Editor | null,
  items: CaseDescriptionOutlineItem[]
): { activeIndex: number; selectHeading: (index: number) => void } {
  const [activeIndex, setActiveIndex] = useState(-1)
  const selectedIndexRef = useRef<number | null>(null)

  useEffect(() => {
    // A new outline (edit, history restore) can shift row indexes.
    selectedIndexRef.current = null
    if (!editor || editor.isDestroyed || items.length === 0) {
      setActiveIndex(-1)
      return
    }
    const viewport = findScrollViewport(editor)
    if (!viewport) {
      return
    }
    const scrollViewport = viewport
    let frame = 0
    function measure() {
      frame = 0
      if (!editor || editor.isDestroyed) {
        return
      }
      if (selectedIndexRef.current !== null) {
        setActiveIndex(selectedIndexRef.current)
        return
      }
      const viewportRect = scrollViewport.getBoundingClientRect()
      const atBottom =
        scrollViewport.scrollTop + scrollViewport.clientHeight >=
        scrollViewport.scrollHeight - 2
      const limit = atBottom
        ? viewportRect.bottom
        : viewportRect.top + ACTIVE_HEADING_OFFSET
      let next = -1
      readHeadingElements(editor).forEach((element, index) => {
        if (element && element.getBoundingClientRect().top <= limit) {
          next = index
        }
      })
      setActiveIndex(next)
    }
    function handleScroll() {
      if (!frame) {
        frame = requestAnimationFrame(measure)
      }
    }
    function handleUserScroll() {
      selectedIndexRef.current = null
    }
    const userScrollEvents = ["wheel", "touchstart", "pointerdown", "keydown"]
    measure()
    scrollViewport.addEventListener("scroll", handleScroll, { passive: true })
    for (const type of userScrollEvents) {
      scrollViewport.addEventListener(type, handleUserScroll, { passive: true })
    }
    return () => {
      scrollViewport.removeEventListener("scroll", handleScroll)
      for (const type of userScrollEvents) {
        scrollViewport.removeEventListener(type, handleUserScroll)
      }
      if (frame) {
        cancelAnimationFrame(frame)
      }
    }
  }, [editor, items])

  const selectHeading = useCallback(
    (index: number) => {
      if (!editor) {
        return
      }
      const element = readHeadingElements(editor)[index]
      if (!element) {
        return
      }
      selectedIndexRef.current = index
      setActiveIndex(index)
      scrollHeadingIntoView(editor, element)
    },
    [editor]
  )

  return { activeIndex, selectHeading }
}

/** Props for {@link CaseDescriptionOutline}. */
export interface CaseDescriptionOutlineProps {
  /** The description editor; headings scroll into view inside its scroll area. */
  editor: Editor | null
  /** Outline from {@link useCaseDescriptionOutline}. */
  items: CaseDescriptionOutlineItem[]
  className?: string
}

/**
 * Left-hand outline of the case description: headings nested by level, with a
 * progress ring for sections that contain a checklist. Hovering a checklist
 * row previews its items, like the Tasks tab's hover card.
 */
export function CaseDescriptionOutline({
  editor,
  items,
  className,
}: CaseDescriptionOutlineProps) {
  const { activeIndex, selectHeading } = useActiveHeading(editor, items)

  return (
    <nav aria-label="Description outline" className={cn("min-h-0", className)}>
      <ScrollArea
        hideScrollbar
        className="h-full [&_[data-radix-scroll-area-viewport]>div]:!block [&_[data-radix-scroll-area-viewport]>div]:!w-full [&_[data-radix-scroll-area-viewport]>div]:!min-w-0 [&_[data-radix-scroll-area-viewport]>div]:!max-w-full"
      >
        <div className="flex flex-col gap-0.5 px-2 pt-8 pb-8">
          {items.map((item, index) => (
            <CaseDescriptionOutlineRow
              // Rows have no stable id; the index matches the heading's
              // document order, which is what clicking resolves against.
              key={index}
              item={item}
              active={index === activeIndex}
              onSelect={() => selectHeading(index)}
            />
          ))}
        </div>
      </ScrollArea>
    </nav>
  )
}

interface CaseDescriptionOutlineRowProps {
  item: CaseDescriptionOutlineItem
  active: boolean
  onSelect: () => void
}

function CaseDescriptionOutlineRow({
  item,
  active,
  onSelect,
}: CaseDescriptionOutlineRowProps) {
  const total = item.tasks.length
  const done = item.tasks.filter((task) => task.checked).length
  const previewItems = useMemo<CaseTaskPreviewItem[]>(
    () =>
      item.tasks.map((task, index) => ({
        id: String(index),
        title: task.text,
        status: task.checked ? "completed" : "todo",
      })),
    [item.tasks]
  )

  const button = (
    <button
      type="button"
      onClick={onSelect}
      aria-current={active ? "location" : undefined}
      aria-label={
        total > 0 ? `${item.text}, ${done} of ${total} done` : item.text
      }
      style={{ paddingLeft: 8 + item.depth * OUTLINE_INDENT_PX }}
      className={cn(
        "flex h-7 w-full min-w-0 shrink-0 items-center gap-2 rounded-md pr-2 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
        active
          ? "bg-accent text-foreground"
          : "text-muted-foreground hover:bg-accent/60 hover:text-foreground"
      )}
    >
      <span className="flex size-3.5 shrink-0 items-center justify-center">
        {total > 0 ? (
          <CaseTaskProgressRing done={done} total={total} />
        ) : (
          <MinusIcon aria-hidden className="size-3 text-muted-foreground/60" />
        )}
      </span>
      <span className="truncate">{item.text}</span>
    </button>
  )

  if (total === 0) {
    return button
  }

  return (
    <HoverCard openDelay={350} closeDelay={100}>
      <HoverCardTrigger asChild>{button}</HoverCardTrigger>
      <HoverCardContent side="right" align="start" className="w-64 p-1">
        <CaseTaskPreviewList items={previewItems} />
      </HoverCardContent>
    </HoverCard>
  )
}
