import type { BuiltinBundleRead, ConnectionRead } from "@/client"
import { turnsOn } from "@/components/onboarding/setup-tracecat-model"

const OKTA: ConnectionRead = {
  id: "okta",
  name: "Okta",
  category: "identity",
  namespace: "okta",
  status: "not_connected",
  auth: [],
}

function makeBundle(overrides: {
  installed: boolean
  needsModel: boolean
}): BuiltinBundleRead {
  return {
    version: "1",
    categories: [{ id: "identity", name: "Identity" }],
    connections: [OKTA],
    skills: [
      {
        slug: "tc-identity-okta",
        description: "Okta skill",
        category: "identity",
        connection: "okta",
        tools: [],
        active: false,
      },
    ],
    agents: [
      {
        slug: "tc-identity-agent",
        name: "Identity agent",
        description: "Identity triage",
        installed: overrides.installed,
        ready: false,
        slots: [
          {
            category: "identity",
            category_name: "Identity",
            required: true,
            active_skills: [],
            connections: ["Okta"],
          },
        ],
        missing_slots: ["identity"],
        needs_model: overrides.needsModel,
      },
    ],
    workflows: [],
    tables: [],
    model: { ready: !overrides.needsModel },
    install: {
      installed: overrides.installed,
      agent_ids: overrides.installed ? { "tc-identity-agent": "id-1" } : {},
      skill_slugs: overrides.installed ? ["tc-identity-okta"] : [],
      table_ids: {},
    },
  }
}

describe("turnsOn", () => {
  it("never predicts an uninstalled agent will turn on", () => {
    const items = turnsOn(
      makeBundle({ installed: false, needsModel: false }),
      OKTA
    )
    expect(items.map((item) => item.kind)).toEqual(["skill"])
  })

  it("lists an installed agent as turning on when only the connection is missing", () => {
    const items = turnsOn(
      makeBundle({ installed: true, needsModel: false }),
      OKTA
    )
    expect(items).toEqual([
      expect.objectContaining({ kind: "skill" }),
      expect.objectContaining({ kind: "agent", alsoNeeds: [] }),
    ])
  })

  it("notes when an installed agent still needs a model", () => {
    const items = turnsOn(
      makeBundle({ installed: true, needsModel: true }),
      OKTA
    )
    expect(items).toEqual([
      expect.objectContaining({ kind: "skill" }),
      expect.objectContaining({ kind: "agent", alsoNeeds: ["a model"] }),
    ])
  })
})
