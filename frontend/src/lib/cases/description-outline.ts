import type { Node as ProseMirrorNode } from "@tiptap/pm/model"

/** One checklist item in a description section. */
export interface DescriptionOutlineTask {
  /** Document position of the task item node. */
  pos: number
  text: string
  checked: boolean
}

/** One heading in the case description outline. */
export interface DescriptionOutlineEntry {
  /** Document position of the heading node; also its stable React key. */
  pos: number
  /** Heading level as authored (1-4). */
  level: number
  text: string
  /**
   * Checklist items in this heading's section, including its subsections:
   * everything up to the next heading of the same or a higher level.
   */
  tasks: DescriptionOutlineTask[]
  children: DescriptionOutlineEntry[]
}

/**
 * Builds a nested heading outline from a TipTap/ProseMirror document.
 *
 * Headings nest by relative level, so an `h3` directly under an `h1` still
 * becomes its child. Empty headings are skipped. Task items are attributed to
 * every heading whose section contains them, so a parent's progress rolls up
 * its subsections. Nested task items count individually.
 */
export function buildDescriptionOutline(
  doc: ProseMirrorNode
): DescriptionOutlineEntry[] {
  const roots: DescriptionOutlineEntry[] = []
  const stack: DescriptionOutlineEntry[] = []

  doc.descendants((node, pos) => {
    const typeName = node.type.name
    if (typeName === "heading") {
      const level = Number(node.attrs.level) || 1
      while (stack.length > 0 && stack[stack.length - 1].level >= level) {
        stack.pop()
      }
      // An untitled heading still ends the sections above it; it just has no
      // outline row of its own.
      const text = node.textContent.trim()
      if (!text) {
        return false
      }
      const entry: DescriptionOutlineEntry = {
        pos,
        level,
        text,
        tasks: [],
        children: [],
      }
      const parent = stack[stack.length - 1]
      if (parent) {
        parent.children.push(entry)
      } else {
        roots.push(entry)
      }
      stack.push(entry)
      return false
    }
    if (typeName === "taskItem") {
      // Nested lists are visited as their own task items, so only the item's
      // own blocks make up its text.
      const text = taskItemText(node)
      if (text && stack.length > 0) {
        const task: DescriptionOutlineTask = {
          pos,
          text,
          checked: Boolean(node.attrs.checked),
        }
        for (const entry of stack) {
          entry.tasks.push(task)
        }
      }
      return true
    }
    return true
  })

  return roots
}

const LIST_NODE_TYPES = new Set(["taskList", "bulletList", "orderedList"])

function taskItemText(node: ProseMirrorNode): string {
  const parts: string[] = []
  node.forEach((child) => {
    if (!LIST_NODE_TYPES.has(child.type.name)) {
      const text = child.textContent.trim()
      if (text) {
        parts.push(text)
      }
    }
  })
  return parts.join(" ")
}

/** Flattens an outline into document order. */
export function flattenDescriptionOutline(
  entries: DescriptionOutlineEntry[]
): DescriptionOutlineEntry[] {
  return entries.flatMap((entry) => [
    entry,
    ...flattenDescriptionOutline(entry.children),
  ])
}
