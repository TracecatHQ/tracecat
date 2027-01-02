import type { ToolCallRead } from "@/client"

/** A tool call with the calls its subagent made under it. */
export interface CallNode<T> {
  call: ToolCallRead
  /** The listed item, or undefined for a parent shown only for context. */
  item: T | undefined
  children: CallNode<T>[]
}

function refKey(sessionId: string, ref: string): string {
  return `${sessionId}:${ref}`
}

/**
 * Nests calls made by a subagent under the call that started it. A parent that
 * is not among `items` is added without an item, so its calls still show where
 * they came from. A parent is numbered when it finishes, after the calls it
 * made, so a branch takes the place of its first listed call.
 */
export function buildCallTree<T>(
  items: readonly T[],
  getCall: (item: T) => ToolCallRead,
  runCalls: readonly ToolCallRead[]
): CallNode<T>[] {
  const calls = new Map<string, ToolCallRead>()
  for (const call of [...runCalls, ...items.map(getCall)]) {
    calls.set(refKey(call.agent_session_id, call.ref), call)
  }
  const listed = new Map(items.map((item) => [getCall(item).id, item]))
  const nodes = new Map<string, CallNode<T>>()
  const roots: CallNode<T>[] = []

  function place(call: ToolCallRead, path: ReadonlySet<string>): CallNode<T> {
    const existing = nodes.get(call.id)
    if (existing) {
      return existing
    }
    const node: CallNode<T> = {
      call,
      item: listed.get(call.id),
      children: [],
    }
    const parent = call.parent_ref
      ? calls.get(refKey(call.agent_session_id, call.parent_ref))
      : undefined
    const nextPath = new Set(path).add(call.id)
    const siblings =
      parent && !nextPath.has(parent.id)
        ? place(parent, nextPath).children
        : roots
    nodes.set(call.id, node)
    siblings.push(node)
    return node
  }

  for (const item of items) {
    place(getCall(item), new Set())
  }
  return roots
}
