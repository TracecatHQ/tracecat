import {
  buildMcpHeaderPatch,
  EMPTY_MCP_HEADER_DRAFT,
  isMcpHeaderDraftDirty,
  validateMcpHeaderDraft,
} from "@/components/integrations/mcp-header-draft"
import { buildMcpIntegrationFormSchema } from "@/components/integrations/mcp-integration-schema"

const STORED = ["X-Api-Key", "X-Tenant"]

describe("MCP header draft", () => {
  it("sends no patch when stored headers are untouched", () => {
    expect(isMcpHeaderDraftDirty(EMPTY_MCP_HEADER_DRAFT)).toBe(false)
    expect(buildMcpHeaderPatch(EMPTY_MCP_HEADER_DRAFT, STORED)).toBeUndefined()
    expect(
      validateMcpHeaderDraft(EMPTY_MCP_HEADER_DRAFT, STORED, { required: true })
    ).toBeNull()
  })

  it("patches only the headers the user changed", () => {
    const draft = {
      replaced: { "X-Api-Key": " new-key " },
      removed: ["X-Tenant"],
      added: [{ id: "1", name: " X-Extra ", value: "extra" }],
    }
    expect(validateMcpHeaderDraft(draft, STORED, { required: true })).toBeNull()
    expect(buildMcpHeaderPatch(draft, STORED)).toEqual({
      set: { "X-Api-Key": "new-key", "X-Extra": "extra" },
      remove: ["X-Tenant"],
    })
  })

  it("treats removing and re-adding the same header case-insensitively as a replacement", () => {
    const draft = {
      replaced: {},
      removed: ["X-Api-Key"],
      added: [{ id: "1", name: "x-api-key", value: "rotated" }],
    }
    expect(validateMcpHeaderDraft(draft, STORED, { required: true })).toBeNull()
    expect(buildMcpHeaderPatch(draft, STORED)).toEqual({
      set: { "x-api-key": "rotated" },
      remove: [],
    })
  })

  it("requires a remaining header for API key auth only", () => {
    const draft = { ...EMPTY_MCP_HEADER_DRAFT, removed: STORED }
    expect(validateMcpHeaderDraft(draft, STORED, { required: true })).toMatch(
      /At least one header/
    )
    expect(
      validateMcpHeaderDraft(draft, STORED, { required: false })
    ).toBeNull()
  })

  it("rejects blank replacements, incomplete and duplicate new headers", () => {
    expect(
      validateMcpHeaderDraft(
        { ...EMPTY_MCP_HEADER_DRAFT, replaced: { "X-Api-Key": " " } },
        STORED,
        { required: true }
      )
    ).toMatch(/new value for X-Api-Key/)
    expect(
      validateMcpHeaderDraft(
        {
          ...EMPTY_MCP_HEADER_DRAFT,
          added: [{ id: "1", name: "X-New", value: "" }],
        },
        STORED,
        { required: true }
      )
    ).toMatch(/both a name and a value/)
    expect(
      validateMcpHeaderDraft(
        {
          ...EMPTY_MCP_HEADER_DRAFT,
          added: [{ id: "1", name: "x-api-key", value: "v" }],
        },
        STORED,
        { required: true }
      )
    ).toMatch(/already set/)
  })
})

describe("buildMcpIntegrationFormSchema in edit mode", () => {
  const values = {
    name: "Acme MCP",
    server_type: "http",
    server_uri: "https://mcp.example.com/mcp",
    auth_type: "CUSTOM",
    oauth_setup: "mcp_discovery",
    custom_credentials: "",
    stdio_args: [],
  }

  it("still requires headers when creating", () => {
    expect(buildMcpIntegrationFormSchema().safeParse(values).success).toBe(
      false
    )
  })

  it("accepts blank custom credentials when stored headers are kept", () => {
    const schema = buildMcpIntegrationFormSchema(new Set(), {
      customCredentialsRequired: false,
    })
    expect(schema.safeParse(values).success).toBe(true)
  })
})
