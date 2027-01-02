import type { ToolCallRead } from "@/client"
import { buildCallTree, type CallNode } from "@/lib/triage-call-tree"

function call(seq: number, parent?: number, session = "s1"): ToolCallRead {
  return {
    id: `${session}-${seq}`,
    agent_session_id: session,
    seq,
    ref: `c${seq}`,
    parent_ref: parent ? `c${parent}` : null,
  } as ToolCallRead
}

function outline(nodes: CallNode<ToolCallRead>[]): unknown[] {
  return nodes.map(({ call, item, children }) => [
    item ? call.ref : `(${call.ref})`,
    ...outline(children),
  ])
}

const tree = (items: ToolCallRead[], run = items) =>
  outline(buildCallTree(items, (item) => item, run))

describe("buildCallTree", () => {
  it("nests a subagent's calls where its work began", () => {
    expect(tree([call(1), call(2, 4), call(3, 4), call(4), call(5)])).toEqual([
      ["c1"],
      ["c4", ["c2"], ["c3"]],
      ["c5"],
    ])
  })

  it("adds a parent that is not listed, for context", () => {
    expect(tree([call(2, 4)], [call(2, 4), call(4)])).toEqual([
      ["(c4)", ["c2"]],
    ])
  })

  it("keeps a call at the top when its parent is unknown or of another run", () => {
    expect(tree([call(2, 4)], [call(4, undefined, "s2")])).toEqual([["c2"]])
  })

  it("does not loop on calls that name each other", () => {
    expect(tree([call(1, 2), call(2, 1)])).toHaveLength(1)
  })
})
