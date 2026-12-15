import type {
  ConnectionRead,
  ContentPackRead,
  WorkspaceAgentModelRead,
} from "@/client"
import {
  affectedOnlineWorkflows,
  affectedOnlineWorkflowsForOAuthProvider,
  affectedOnlineWorkflowsForSecret,
  agentReadiness,
  builtinReadinessFor,
  builtinSecretGap,
  contentPackCounts,
  formatScheduleCadence,
  pickPreferredDefaultModel,
  pluralize,
  skillReadiness,
  tryAgentHref,
  turnsOn,
  workflowReadiness,
} from "@/components/onboarding/setup-tracecat-model"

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
}): ContentPackRead {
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
      skill_ids: overrides.installed ? { "tc-identity-okta": "skill-1" } : {},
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
      expect.objectContaining({ kind: "agent" }),
    ])
  })

  it("includes built-in workflows that require the connection", () => {
    const bundle: ContentPackRead = {
      ...makeBundle({ installed: true, needsModel: false }),
      workflows: [
        {
          alias: "tc_inventory_okta",
          title: "Okta inventory",
          installed: true,
          active: false,
          ready: false,
          requires: ["okta"],
          missing_connections: ["okta"],
        },
      ],
    }
    const items = turnsOn(bundle, OKTA)
    expect(items.map((item) => item.kind)).toEqual([
      "skill",
      "agent",
      "workflow",
    ])
  })
})

describe("tryAgentHref", () => {
  it("encodes a starter prompt and omits blank prompts", () => {
    expect(
      tryAgentHref("workspace-1", "agent-1", "  Find suspicious activity  ")
    ).toBe(
      "/workspaces/workspace-1/chat?preset=agent-1&prompt=Find+suspicious+activity"
    )
    expect(tryAgentHref("workspace-1", "agent-1", "  ")).toBe(
      "/workspaces/workspace-1/chat?preset=agent-1"
    )
  })
})

describe("workflow impact and schedule helpers", () => {
  it("lists online built-in workflows affected by disconnecting a vendor, secret, or OAuth provider", () => {
    const bundle: ContentPackRead = {
      ...makeBundle({ installed: true, needsModel: false }),
      connections: [
        {
          id: "crowdstrike",
          name: "CrowdStrike Falcon",
          category: "edr",
          namespace: "tools.crowdstrike",
          status: "connected",
          auth: [
            {
              id: "api_client",
              name: "API client",
              kind: "secret",
              secret: "crowdstrike",
              keys: ["CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"],
              satisfied: true,
            },
          ],
        },
        {
          id: "jira",
          name: "Jira",
          category: "ticketing",
          namespace: "tools.jira",
          status: "connected",
          auth: [
            {
              id: "oauth",
              name: "Atlassian OAuth",
              kind: "oauth",
              provider_id: "atlassian",
              satisfied: true,
            },
          ],
        },
      ],
      workflows: [
        {
          alias: "tc_inventory_crowdstrike",
          title: "CrowdStrike device inventory",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          online: true,
        },
        {
          alias: "tc_inventory_crowdstrike_offline",
          title: "CrowdStrike offline",
          installed: true,
          active: true,
          ready: true,
          requires: ["crowdstrike"],
          online: false,
        },
        {
          alias: "tc_jira_sync",
          title: "Jira sync",
          installed: true,
          active: true,
          ready: true,
          requires: ["jira"],
          online: true,
        },
      ],
    }

    expect(
      affectedOnlineWorkflows(bundle, "crowdstrike").map((w) => w.alias)
    ).toEqual(["tc_inventory_crowdstrike"])
    expect(
      affectedOnlineWorkflowsForSecret(bundle, "crowdstrike", "default").map(
        (w) => w.alias
      )
    ).toEqual(["tc_inventory_crowdstrike"])
    expect(
      affectedOnlineWorkflowsForSecret(bundle, "crowdstrike", "staging")
    ).toEqual([])
    expect(
      affectedOnlineWorkflowsForOAuthProvider(bundle, "atlassian").map(
        (w) => w.alias
      )
    ).toEqual(["tc_jira_sync"])
    expect(contentPackCounts(bundle).workflowsReady).toBe(3)
    expect(
      formatScheduleCadence({
        id: "s1",
        status: "offline",
        every_seconds: 3600,
      })
    ).toBe("Every hour")
    expect(
      formatScheduleCadence({ id: "s2", status: "online", cron: "0 * * * *" })
    ).toBe("0 * * * *")
  })
})

function makeModel(
  id: string,
  model_provider: string,
  model_name: string,
  deprecated = false
): WorkspaceAgentModelRead {
  return {
    id,
    custom_provider_id: null,
    organization_id: null,
    model_provider,
    model_name,
    model_metadata: null,
    lifecycle: deprecated
      ? { status: "deprecated", retires_on: "2027-01-01" }
      : null,
    reasoning_levels: null,
    default_reasoning_level: "medium",
    context_window_warning: null,
    matched_entry: null,
    match_source: "none",
    override_unavailable: false,
  }
}

describe("pickPreferredDefaultModel", () => {
  it("picks the preferred non-deprecated model for the configured provider", () => {
    const picked = pickPreferredDefaultModel(
      [
        makeModel("m1", "anthropic", "claude-4-opus-20250514"),
        makeModel("m2", "anthropic", "claude-sonnet-4-6"),
        makeModel("m3", "openai", "gpt-5.4"),
      ],
      "anthropic"
    )
    expect(picked?.id).toBe("m2")
  })

  it("skips deprecated models when a current model is available", () => {
    const picked = pickPreferredDefaultModel(
      [
        makeModel("m1", "openai", "gpt-5.4", true),
        makeModel("m2", "openai", "gpt-5", false),
      ],
      "openai"
    )
    expect(picked?.id).toBe("m2")
  })

  it("returns undefined when no enabled model matches the configured provider", () => {
    const picked = pickPreferredDefaultModel(
      [makeModel("m1", "openai", "gpt-5.4")],
      "anthropic"
    )
    expect(picked).toBeUndefined()
  })
})

describe("pluralize", () => {
  it("formats singular and plural counts cleanly", () => {
    expect(pluralize(0, "skill")).toBe("0 skills")
    expect(pluralize(1, "skill")).toBe("1 skill")
    expect(pluralize(2, "skill")).toBe("2 skills")
  })
})

describe("builtinSecretGap", () => {
  function pack(connection: Partial<ConnectionRead>): ContentPackRead {
    return {
      connections: [
        {
          id: "okta",
          name: "Okta",
          category: "identity",
          namespace: "tools.okta",
          status: "incomplete",
          auth: [
            {
              id: "api_token",
              name: "API token",
              kind: "secret",
              secret: "okta",
              satisfied: true,
              missing_keys: [],
            },
          ],
          settings: [
            {
              key: "base_url",
              name: "Okta domain URL",
              required: true,
              is_set: false,
            },
          ],
          ...connection,
        },
      ],
    } as unknown as ContentPackRead
  }

  it("says Needs URL when only the base URL is missing", () => {
    expect(builtinSecretGap(pack({}), "okta")).toEqual({
      connectionId: "okta",
      connectionName: "Okta",
      label: "Needs URL",
    })
  })

  it("names missing secret keys before settings", () => {
    const gap = builtinSecretGap(
      pack({
        auth: [
          {
            id: "api_token",
            name: "API token",
            kind: "secret",
            secret: "okta",
            satisfied: false,
            missing_keys: ["OKTA_API_TOKEN"],
          },
        ],
      }),
      "okta"
    )
    expect(gap?.label).toBe("Needs OKTA_API_TOKEN")
  })

  it("returns null for complete connections and unrelated secrets", () => {
    expect(builtinSecretGap(pack({ status: "connected" }), "okta")).toBeNull()
    expect(builtinSecretGap(pack({}), "splunk")).toBeNull()
    expect(builtinSecretGap(undefined, "okta")).toBeNull()
  })
})

describe("built-in readiness", () => {
  it("matches the Library page labels for skills and agents", () => {
    const pack = makeBundle({ installed: true, needsModel: false })

    expect(skillReadiness(pack, pack.skills[0], true)).toMatchObject({
      on: false,
      label: "Inactive",
      reason: null,
      connect: { connectionId: "okta", label: "Connect" },
    })
    expect(skillReadiness(pack, pack.skills[0], false)).toMatchObject({
      reason: "Connect Okta",
      connect: null,
    })
    expect(agentReadiness(pack, pack.agents[0], true)).toMatchObject({
      on: false,
      label: "Not ready",
      reason: null,
      connect: { connectionId: "okta", label: "Connect Identity" },
    })
    expect(agentReadiness(pack, pack.agents[0], false).reason).toBe(
      "Connect Identity"
    )
  })

  it("reports a ready workflow's schedule state", () => {
    const pack = makeBundle({ installed: true, needsModel: false })
    const workflow = {
      alias: "tc_inventory_okta",
      title: "Okta inventory",
      description: "",
      installed: true,
      active: true,
      ready: true,
      requires: ["okta"],
      missing_connections: [],
      schedules: [
        { id: "sch-1", status: "offline" as const, every_seconds: 3600 },
      ],
      online: false,
    }
    expect(workflowReadiness(pack, workflow, true)).toMatchObject({
      on: true,
      label: "Ready",
      schedule: "Schedule offline",
      connect: null,
    })
  })

  it("finds readiness by local id and ignores other resources", () => {
    const pack = makeBundle({ installed: true, needsModel: false })

    expect(builtinReadinessFor(pack, "agent_preset", "id-1", true)?.label).toBe(
      "Not ready"
    )
    expect(builtinReadinessFor(pack, "skill", "skill-1", true)?.label).toBe(
      "Inactive"
    )
    expect(builtinReadinessFor(pack, "skill", "my-own-skill", true)).toBeNull()
    expect(builtinReadinessFor(undefined, "skill", "skill-1", true)).toBeNull()
  })

  it("matches a workflow's short wf_ id against the installed UUID", () => {
    const base = makeBundle({ installed: true, needsModel: false })
    const pack: ContentPackRead = {
      ...base,
      workflows: [
        {
          alias: "tc_inventory_okta",
          title: "Okta inventory",
          description: "",
          installed: true,
          active: false,
          ready: false,
          requires: ["okta"],
          missing_connections: ["okta"],
          schedules: [],
          online: false,
        },
      ],
      install: {
        ...base.install,
        workflow_ids: {
          tc_inventory_okta: "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
        },
      },
    }

    // Workflow list and directory APIs return the short id.
    expect(
      builtinReadinessFor(pack, "workflow", "wf_3nF1fBrbY6AIX7Mr2qhEpR", true)
        ?.label
    ).toBe("Not ready")
    expect(
      builtinReadinessFor(
        pack,
        "workflow",
        "6f1c2a7e-3b4d-4e5f-9a1b-2c3d4e5f6a7b",
        true
      )?.label
    ).toBe("Not ready")
    expect(
      builtinReadinessFor(pack, "workflow", "wf_0000000000000000000001", true)
    ).toBeNull()
  })
})
