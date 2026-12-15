import type {
  AgentProviderKeyBindingRead,
  AgentProviderKeyRead,
} from "@/client"
import {
  describeAssignments,
  resolveKey,
  setTargetKey,
} from "@/components/organization/org-agent-provider-keys"

const mockCreate = jest.fn()
const mockReplace = jest.fn()
const mockDelete = jest.fn()

jest.mock("@/client", () => ({
  createAgentProviderKeyBinding: (...args: unknown[]) => mockCreate(...args),
  replaceAgentProviderKeyBindingKey: (...args: unknown[]) =>
    mockReplace(...args),
  deleteAgentProviderKeyBinding: (...args: unknown[]) => mockDelete(...args),
}))

function key(id: string, isCorrupted = false): AgentProviderKeyRead {
  return {
    id,
    provider: "openai",
    name: `Key ${id}`,
    auth_method: "api_key",
    credential_keys: ["OPENAI_API_KEY"],
    is_corrupted: isCorrupted,
    created_at: "",
    updated_at: "",
  }
}

function binding(
  id: string,
  keyId: string,
  workspaceId: string,
  presetId: string | null = null
): AgentProviderKeyBindingRead {
  return {
    id,
    key_id: keyId,
    provider: "openai",
    workspace_id: workspaceId,
    preset_id: presetId,
    created_at: "",
  }
}

const NAMES = {
  workspaces: new Map([
    ["ws1", "SecOps"],
    ["ws2", "Sandbox"],
    ["ws3", "AppSec"],
  ]),
  presets: new Map([["p1", "Rule writer"]]),
}

describe("describeAssignments", () => {
  it("names up to two workspaces, a single preset, and counts the rest", () => {
    expect(describeAssignments([], NAMES)).toBe("Unset")
    expect(
      describeAssignments(
        [binding("b1", "k", "ws1"), binding("b2", "k", "ws2")],
        NAMES
      )
    ).toBe("SecOps, Sandbox")
    expect(describeAssignments([binding("b1", "k", "ws1", "p1")], NAMES)).toBe(
      "Rule writer (preset)"
    )
    expect(
      describeAssignments(
        [
          binding("b1", "k", "ws1"),
          binding("b2", "k", "ws2"),
          binding("b3", "k", "ws3"),
          binding("b4", "k", "ws1", "p1"),
        ],
        NAMES
      )
    ).toBe("3 workspaces · 1 preset")
  })
})

describe("resolveKey", () => {
  const keysById = new Map([
    ["k1", key("k1")],
    ["k2", key("k2")],
    ["bad", key("bad", true)],
  ])
  const resolve = (
    bindings: AgentProviderKeyBindingRead[],
    presetId: string | null,
    allowsDefault = true,
    defaultConfigured = true
  ) =>
    resolveKey({
      bindings,
      keysById,
      target: { workspaceId: "ws1", presetId },
      provider: "openai",
      allowsDefault,
      defaultConfigured,
    })

  it("prefers the preset key, then the workspace key, then the default", () => {
    const bindings = [
      binding("b1", "k1", "ws1"),
      binding("b2", "k2", "ws1", "p1"),
    ]
    expect(resolve(bindings, "p1")).toEqual({
      source: "preset",
      key: keysById.get("k2"),
    })
    expect(resolve(bindings, "p2")).toEqual({
      source: "workspace",
      key: keysById.get("k1"),
    })
    expect(resolve([], null)).toEqual({ source: "default" })
  })

  it("never falls back past a bound key or a disallowed default", () => {
    expect(resolve([binding("b1", "bad", "ws1")], null).source).toBe("repair")
    expect(resolve([], null, false).source).toBe("missing")
    expect(resolve([], null, true, false).source).toBe("missing")
  })
})

describe("setTargetKey", () => {
  const target = { workspaceId: "ws1", presetId: null }
  const bound = [binding("b1", "k1", "ws1")]

  beforeEach(() => {
    jest.clearAllMocks()
  })

  it("creates, swaps or deletes with one call, and skips no-ops", async () => {
    await setTargetKey([], target, "openai", "k1")
    expect(mockCreate).toHaveBeenCalledWith({
      requestBody: { key_id: "k1", workspace_id: "ws1", preset_id: null },
    })

    await setTargetKey(bound, target, "openai", "k2")
    expect(mockReplace).toHaveBeenCalledWith({
      bindingId: "b1",
      requestBody: { key_id: "k2" },
    })

    await setTargetKey(bound, target, "openai", null)
    expect(mockDelete).toHaveBeenCalledWith({ bindingId: "b1" })

    await setTargetKey(bound, target, "openai", "k1")
    await setTargetKey([], target, "openai", null)
    expect(mockCreate).toHaveBeenCalledTimes(1)
    expect(mockReplace).toHaveBeenCalledTimes(1)
    expect(mockDelete).toHaveBeenCalledTimes(1)
  })
})
