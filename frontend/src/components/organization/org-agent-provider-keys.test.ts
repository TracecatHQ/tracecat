import type {
  AgentProviderKeyBindingRead,
  AgentProviderKeyRead,
} from "@/client"
import {
  BLOCK_DEFAULT,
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
  keyId: string | null,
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
    defaultConfigured = true
  ) =>
    resolveKey({
      bindings,
      keysById,
      target: { workspaceId: "ws1", presetId },
      provider: "openai",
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
      fromPreset: true,
    })
    expect(resolve(bindings, "p2")).toEqual({
      source: "workspace",
      key: keysById.get("k1"),
      fromPreset: false,
    })
    expect(resolve([], null)).toEqual({ source: "default" })
  })

  it("never falls back past a bound key or a block", () => {
    expect(resolve([binding("b1", "bad", "ws1")], null).source).toBe("repair")
    expect(resolve([binding("b1", null, "ws1")], null).source).toBe("blocked")
    expect(resolve([], null, false).source).toBe("missing")
  })

  it("lets a preset block skip the workspace key", () => {
    const bindings = [
      binding("b1", "k1", "ws1"),
      binding("b2", null, "ws1", "p1"),
    ]
    expect(resolve(bindings, "p1")).toEqual({
      source: "blocked",
      fromPreset: true,
    })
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
      requestBody: {
        key_id: "k1",
        provider: "openai",
        workspace_id: "ws1",
        preset_id: null,
      },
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

  it("blocks the default with a keyless binding and swaps to and from it", async () => {
    await setTargetKey([], target, "openai", BLOCK_DEFAULT)
    expect(mockCreate).toHaveBeenCalledWith({
      requestBody: {
        key_id: null,
        provider: "openai",
        workspace_id: "ws1",
        preset_id: null,
      },
    })

    await setTargetKey(bound, target, "openai", BLOCK_DEFAULT)
    expect(mockReplace).toHaveBeenLastCalledWith({
      bindingId: "b1",
      requestBody: { key_id: null },
    })

    const blocked = [binding("b2", null, "ws1")]
    await setTargetKey(blocked, target, "openai", BLOCK_DEFAULT)
    await setTargetKey(blocked, target, "openai", "k1")
    expect(mockReplace).toHaveBeenLastCalledWith({
      bindingId: "b2",
      requestBody: { key_id: "k1" },
    })
    expect(mockReplace).toHaveBeenCalledTimes(2)
  })
})
