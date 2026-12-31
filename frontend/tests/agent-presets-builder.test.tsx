import type { EnabledModelOption } from "@/components/agents/agent-model-combobox"
import {
  AGENT_PRESET_PUBLISHING_FIELDS,
  buildAgentPresetUpdatePayload,
  buildDuplicateAgentPresetPayload,
  buildDuplicateAgentSlug,
  buildSkillCommandItemValue,
  canOfferWorkspaceDefaultModel,
  canSubmitAgentPresetForm,
  effectiveDefaultReasoningLevel,
  getActiveReasoningLevels,
  getAgentPresetErrorMessage,
  isInheritedDefaultModelReady,
  REASONING_LEVELS,
  selectableReasoningLevels,
} from "@/lib/agent-presets"

describe("getAgentPresetErrorMessage", () => {
  it("explains the effective tool count and limit", () => {
    const error = Object.assign(new Error("Bad request"), {
      body: {
        detail: {
          code: "agent_tool_limit_exceeded",
          message: "Invalid preset configuration",
          tool_count: 140,
          max_tools: 128,
        },
      },
    })

    expect(getAgentPresetErrorMessage(error, "Save failed.")).toBe(
      "This agent has 140 tools; the limit is 128."
    )
  })

  it("shows the message from a structured validation detail", () => {
    const error = Object.assign(new Error("Bad request"), {
      body: {
        detail: {
          code: "skill_not_published",
          message: "Only published skills can be attached.",
        },
      },
    })
    expect(getAgentPresetErrorMessage(error, "Save failed.")).toBe(
      "Only published skills can be attached."
    )
  })

  it("preserves a string API detail", () => {
    const error = Object.assign(new Error("Bad request"), {
      body: { detail: "Agent preset slug already exists" },
    })

    expect(getAgentPresetErrorMessage(error, "Save failed.")).toBe(
      "Agent preset slug already exists"
    )
  })

  it.each([null, undefined, {}, "unknown error"])(
    "uses the fallback when no API message is available: %p",
    (error) => {
      expect(getAgentPresetErrorMessage(error, "Save failed.")).toBe(
        "Save failed."
      )
    }
  )
})

const presetPayload = {
  name: "Triage agent",
  model_name: "gpt-4o-mini",
  model_provider: "openai",
  skills: [{ skill_id: "784dd826-072e-46f1-95a4-08d3417c784f" }],
}

// Mirrors `AgentPresetService.EXECUTION_FIELDS` in
// `tracecat/agent/preset/service.py`. Update both sides together.
const BACKEND_EXECUTION_FIELDS = [
  "instructions",
  "model_name",
  "model_provider",
  "catalog_id",
  "base_url",
  "output_type",
  "actions",
  "namespaces",
  "tool_approvals",
  "tool_tunnels",
  "mcp_integrations",
  "agents",
  "retries",
  "reasoning_effort",
  "enable_internet_access",
]

describe("AGENT_PRESET_PUBLISHING_FIELDS", () => {
  it("matches the backend execution fields that cut a new preset version", () => {
    expect([...AGENT_PRESET_PUBLISHING_FIELDS].sort()).toEqual(
      // inherit_default_model has no backend column: it is stored as the
      // sentinel model_name/model_provider pair, so changing it publishes.
      [...BACKEND_EXECUTION_FIELDS, "inherit_default_model"].sort()
    )
  })
})

describe("buildAgentPresetUpdatePayload", () => {
  it("omits unchanged skill bindings from preset updates", () => {
    const update = buildAgentPresetUpdatePayload(presetPayload, {
      skillsChanged: false,
    })

    expect(update).not.toHaveProperty("skills")
  })

  it("includes changed skill bindings in preset updates", () => {
    const update = buildAgentPresetUpdatePayload(presetPayload, {
      skillsChanged: true,
    })

    expect(update.skills).toEqual(presetPayload.skills)
  })
})

describe("canSubmitAgentPresetForm", () => {
  it("keeps save disabled for new presets until model config is present", () => {
    expect(
      canSubmitAgentPresetForm({
        mode: "create",
        isDirty: true,
        name: "QA Save Debug Agent",
        modelProvider: "",
        modelName: "",
      })
    ).toBe(false)
  })

  it("allows save for new presets once required model config is present", () => {
    expect(
      canSubmitAgentPresetForm({
        mode: "create",
        isDirty: false,
        name: "QA Save Debug Agent",
        modelProvider: "openai",
        modelName: "gpt-4o-mini",
      })
    ).toBe(true)
  })

  it("allows save for edited presets when the form is dirty and required fields are present", () => {
    expect(
      canSubmitAgentPresetForm({
        mode: "edit",
        isDirty: true,
        name: "Existing agent",
        modelProvider: "openai",
        modelName: "gpt-4o-mini",
      })
    ).toBe(true)
  })

  it("keeps save disabled for edited presets when required fields are whitespace only", () => {
    expect(
      canSubmitAgentPresetForm({
        mode: "edit",
        isDirty: true,
        name: "   ",
        modelProvider: "   ",
        modelName: "   ",
      })
    ).toBe(false)
  })

  it("builds stable duplicate agent slugs with numeric suffixes", () => {
    expect(buildDuplicateAgentSlug("triage-agent", [])).toBe(
      "copy-of-triage-agent"
    )
    expect(
      buildDuplicateAgentSlug("triage-agent", ["copy-of-triage-agent"])
    ).toBe("copy-of-triage-agent-2")
    expect(
      buildDuplicateAgentSlug("triage-agent", [
        "copy-of-triage-agent",
        "copy-of-triage-agent-2",
      ])
    ).toBe("copy-of-triage-agent-3")
  })

  it("copies agent preset payload fields while renaming the duplicate", () => {
    const duplicated = buildDuplicateAgentPresetPayload(
      {
        id: "preset-1",
        workspace_id: "ws-1",
        name: "Triage agent",
        slug: "triage-agent",
        description: "Handles inbound incidents",
        instructions: "Investigate alerts",
        model_name: "gpt-4o-mini",
        model_provider: "openai",
        base_url: null,
        output_type: null,
        actions: ["core.http_request"],
        namespaces: ["core.http_request"],
        tool_approvals: { "core.http_request": true },
        mcp_integrations: ["mcp-1"],
        retries: 2,
        enable_thinking: true,
        enable_internet_access: true,
        created_at: "2026-03-13T12:00:00Z",
        updated_at: "2026-03-13T12:00:00Z",
      },
      ["triage-agent"]
    )

    expect(duplicated.name).toBe("Copy of Triage agent")
    expect(duplicated.slug).toBe("copy-of-triage-agent")
    expect(duplicated.instructions).toBe("Investigate alerts")
    expect(duplicated.actions).toEqual(["core.http_request"])
    expect(duplicated.enable_internet_access).toBe(true)
  })

  it("keeps skill picker command values safe when skill descriptions contain selector metacharacters", () => {
    const skillId = "784dd826-072e-46f1-95a4-08d3417c784f"
    const skillName = "investigate-mailbox-delegation"
    const unsafeDescription =
      '"][data-value="investigate-mailbox-delegation use this skill to investigate alerts"]'
    const value = buildSkillCommandItemValue({
      id: skillId,
      name: skillName,
      description: unsafeDescription,
    })

    expect(value).not.toContain(unsafeDescription)
    expect(value).toContain(skillName)
    expect(value).toContain("use-this-skill-to-investigate-alerts")
    expect(() => {
      document.querySelector(`[cmdk-item=""][data-value="${value}"]`)
    }).not.toThrow()
  })

  it("keeps skill descriptions searchable in safe command values", () => {
    const value = buildSkillCommandItemValue({
      id: "784dd826-072e-46f1-95a4-08d3417c784f",
      name: "mailbox-skill",
      description: "Investigates delegation alerts",
    })

    expect(value).toContain("investigates-delegation-alerts")
  })

  it("keeps non-ASCII skill descriptions searchable in safe command values", () => {
    const value = buildSkillCommandItemValue({
      id: "784dd826-072e-46f1-95a4-08d3417c784f",
      name: "mailbox-skill",
      description: "メール調査 Café alerts",
    })

    expect(value).toContain("メール調査-café-alerts")
    expect(() => {
      document.querySelector(`[cmdk-item=""][data-value="${value}"]`)
    }).not.toThrow()
  })
})

describe("canOfferWorkspaceDefaultModel", () => {
  it("offers Workspace default when the built-in content pack is available", () => {
    expect(
      canOfferWorkspaceDefaultModel({
        builtinContentPackEnabled: true,
        savedInheritsDefaultModel: false,
      })
    ).toBe(true)
  })

  it("hides it for pinned presets when the content pack is unavailable", () => {
    expect(
      canOfferWorkspaceDefaultModel({
        builtinContentPackEnabled: false,
        savedInheritsDefaultModel: false,
      })
    ).toBe(false)
  })

  it("keeps it for a preset that already inherits when the pack is unavailable", () => {
    expect(
      canOfferWorkspaceDefaultModel({
        builtinContentPackEnabled: false,
        savedInheritsDefaultModel: true,
      })
    ).toBe(true)
  })
})

describe("isInheritedDefaultModelReady", () => {
  const defaultModelOption: EnabledModelOption = {
    catalogId: "default",
    sourceId: null,
    modelName: "gpt-5",
    modelProvider: "openai",
    iconId: "openai",
    displayName: "GPT-5",
    label: "GPT-5",
    metadata: "openai",
    sourceName: "OpenAI",
    sourceType: "catalog",
    lifecycle: null,
    reasoningLevels: null,
  }

  it("waits for model options to load", () => {
    expect(
      isInheritedDefaultModelReady({
        enabledModelsLoaded: false,
        defaultModelOption,
      })
    ).toBe(false)
  })

  it("rejects model-list errors and missing defaults", () => {
    expect(
      isInheritedDefaultModelReady({
        enabledModelsLoaded: true,
        enabledModelsError: new Error("failed"),
        defaultModelOption,
      })
    ).toBe(false)
    expect(
      isInheritedDefaultModelReady({
        enabledModelsLoaded: true,
        defaultModelOption: null,
      })
    ).toBe(false)
  })

  it("accepts a resolved default after a successful model-list load", () => {
    expect(
      isInheritedDefaultModelReady({
        enabledModelsLoaded: true,
        defaultModelOption,
      })
    ).toBe(true)
  })
})

describe("selectableReasoningLevels", () => {
  it("offers every level when the model's levels are unknown", () => {
    expect(selectableReasoningLevels(null, "low")).toEqual([
      ...REASONING_LEVELS,
    ])
  })

  it("offers the model's levels in order", () => {
    expect(selectableReasoningLevels(["high", "off", "low"], "low")).toEqual([
      "off",
      "low",
      "high",
    ])
  })

  it("offers only the model's levels for a model-default preset", () => {
    expect(selectableReasoningLevels(["low", "high"], null)).toEqual([
      "low",
      "high",
    ])
  })

  it("keeps a saved level the model does not support", () => {
    expect(selectableReasoningLevels(["low", "high"], "max")).toEqual([
      "low",
      "high",
      "max",
    ])
  })

  it("uses the inherited default model's reasoning levels when Workspace default is selected", () => {
    const levels = getActiveReasoningLevels({
      inheritDefaultModel: true,
      defaultModelOption: { reasoningLevels: ["off"] },
      selectedModel: null,
    })
    expect(levels).toEqual(["off"])
    expect(selectableReasoningLevels(levels, null)).toEqual(["off"])

    expect(
      getActiveReasoningLevels({
        inheritDefaultModel: false,
        defaultModelOption: { reasoningLevels: ["off"] },
        selectedModel: { reasoningLevels: ["low", "high"] },
      })
    ).toEqual(["low", "high"])
  })

  it("resolves effective default reasoning to medium, rounded to supported levels, or off for non-reasoning", () => {
    expect(effectiveDefaultReasoningLevel(null)).toBe("medium")
    expect(
      effectiveDefaultReasoningLevel(["off", "low", "medium", "high", "max"])
    ).toBe("medium")
    expect(effectiveDefaultReasoningLevel(["low", "high"])).toBe("low")
    expect(effectiveDefaultReasoningLevel(["off", "high"])).toBe("high")
    expect(effectiveDefaultReasoningLevel(["off"])).toBe("off")
  })
})
