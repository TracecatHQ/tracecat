import { render } from "@testing-library/react"
import type { ReactElement } from "react"
import {
  DatabricksIcon,
  getIcon,
  getIconSource,
  getMcpProviderIconId,
  getModelProviderIconId,
  MicrosoftGraphIcon,
  MicrosoftIcon,
  MicrosoftIntuneIcon,
  MicrosoftOneDriveIcon,
  MicrosoftOutlookIcon,
  OnePasswordIcon,
  providerIcons,
  SalesforceIcon,
  SecretIcon,
  SnowflakeIcon,
  secretIcons,
  UDFIcons,
  ZoomIcon,
} from "@/components/icons"

const DATABRICKS_RED = "#FF3621"
const SNOWFLAKE_BLUE = "#29B5E8"

/** Fragment ids declared by the official Microsoft marks. */
const GRAPH_CLIP_ID = "tracecat-microsoft-graph-clip"
const OUTLOOK_GRADIENT_ID = "tracecat-microsoft-outlook-gradient"

/** Ids of every `<clipPath>`/gradient the rendered markup declares. */
function renderedFragmentIds(node: ReactElement): string[] {
  const { container } = render(node)
  return Array.from(
    container.querySelectorAll("clipPath, linearGradient, radialGradient")
  ).map((element) => element.id)
}

/** Every id referenced through a `url(#…)` attribute value. */
function referencedFragmentIds(container: HTMLElement): string[] {
  const references: string[] = []
  for (const element of Array.from(container.querySelectorAll("*"))) {
    for (const attribute of Array.from(element.attributes)) {
      const match = attribute.value.match(/^url\(#(.+)\)$/)
      if (match?.[1]) {
        references.push(match[1])
      }
    }
  }
  return references
}

/** Render an icon element and return the rendered container. */
function renderIcon(element: JSX.Element): HTMLElement {
  return render(element).container
}

/** Read the accessible title of the first SVG an icon element renders. */
function svgTitle(element: JSX.Element): string | null {
  return renderIcon(element).querySelector("svg > title")?.textContent ?? null
}

describe("Microsoft registry icon mappings", () => {
  it.each(["tools.microsoft_graph_sdk", "tools.microsoft_graph_security"])(
    "renders the Microsoft Graph mark for %s",
    (namespace) => {
      const Icon = UDFIcons[namespace]
      expect(renderedFragmentIds(<Icon />)).toContain(GRAPH_CLIP_ID)
    }
  )

  it("renders the Microsoft Outlook mark for its tool namespace", () => {
    const Icon = UDFIcons["tools.microsoft_outlook"]
    expect(renderedFragmentIds(<Icon />)).toContain(OUTLOOK_GRADIENT_ID)
  })

  it.each(["microsoft_graph", "microsoft_graph_security"])(
    "renders the Microsoft Graph mark for the %s provider",
    (providerId) => {
      const Icon = providerIcons[providerId]
      expect(renderedFragmentIds(<Icon />)).toContain(GRAPH_CLIP_ID)
    }
  )

  it("renders the Microsoft Outlook mark for the microsoft_outlook provider", () => {
    const Icon = providerIcons.microsoft_outlook
    expect(renderedFragmentIds(<Icon />)).toContain(OUTLOOK_GRADIENT_ID)
  })
})

describe("Microsoft Intune and OneDrive icons", () => {
  it.each([
    ["microsoft_intune", "Microsoft Intune"],
    ["microsoft_onedrive", "Microsoft OneDrive"],
  ])("maps the %s provider and tool namespace to its mark", (id, title) => {
    const Icon = providerIcons[id]
    expect(Icon).toBeDefined()
    expect(svgTitle(<Icon />)).toBe(title)
    expect(svgTitle(getIcon(`tools.${id}`))).toBe(title)
  })

  it("keeps the Intune gradients distinct from other Microsoft marks", () => {
    const { container } = render(
      <>
        <MicrosoftGraphIcon />
        <MicrosoftOutlookIcon />
        <MicrosoftIntuneIcon />
        <MicrosoftOneDriveIcon />
      </>
    )
    const declared = Array.from(
      container.querySelectorAll("clipPath, linearGradient, radialGradient")
    ).map((element) => element.id)
    expect(new Set(declared).size).toBe(declared.length)
    const referenced = referencedFragmentIds(container)
    expect(referenced.filter((id) => !declared.includes(id))).toEqual([])
  })
})

describe("Microsoft icon SVG fragment ids", () => {
  it("keeps the Graph and Outlook marks from sharing fragment ids", () => {
    const graphIds = new Set(renderedFragmentIds(<MicrosoftGraphIcon />))
    const outlookIds = renderedFragmentIds(<MicrosoftOutlookIcon />)
    expect(outlookIds.filter((id) => graphIds.has(id))).toEqual([])
  })

  it("resolves every url(#…) reference when both marks share a page", () => {
    const { container } = render(
      <>
        <MicrosoftGraphIcon />
        <MicrosoftOutlookIcon />
        <MicrosoftGraphIcon />
      </>
    )
    const declared = new Set(
      Array.from(
        container.querySelectorAll("clipPath, linearGradient, radialGradient")
      ).map((element) => element.id)
    )
    const referenced = referencedFragmentIds(container)
    expect(referenced.length).toBeGreaterThan(0)
    expect(referenced.filter((id) => !declared.has(id))).toEqual([])
  })
})

describe("MicrosoftIcon sizing", () => {
  it("applies className and leaves sizing to CSS", () => {
    const { container } = render(<MicrosoftIcon className="size-full" />)
    const svg = container.querySelector("svg")
    expect(svg).toHaveClass("size-full")
    expect(svg).not.toHaveAttribute("width")
    expect(svg).not.toHaveAttribute("height")
  })

  it("is sized by the shared registry renderer", () => {
    const Icon = UDFIcons["tools.microsoft_graph_security"]
    const { container } = render(<Icon />)
    expect(container.querySelector("svg")).toHaveClass("size-full")
  })
})

describe("Databricks and Snowflake brand marks", () => {
  it("renders self-contained vectors in the official brand colors", () => {
    const databricks = renderIcon(<DatabricksIcon />)
    expect(databricks.querySelector("svg > title")?.textContent).toBe(
      "Databricks"
    )
    expect(
      databricks.querySelector(`[fill="${DATABRICKS_RED}"]`)
    ).not.toBeNull()

    const snowflake = renderIcon(<SnowflakeIcon />)
    expect(snowflake.querySelector("svg > title")?.textContent).toBe(
      "Snowflake"
    )
    expect(
      snowflake.querySelectorAll(`[fill="${SNOWFLAKE_BLUE}"]`).length
    ).toBe(2)

    // No <image>: the marks must stay vector, never an embedded raster.
    expect(databricks.querySelector("image")).toBeNull()
    expect(snowflake.querySelector("image")).toBeNull()
  })

  it("keeps the registration mark that Snowflake's brand guide requires", () => {
    // The bug occupies the first 52.15 units of the viewBox; the second path is
    // the registration mark tucked into its empty top-right corner.
    const snowflake = renderIcon(<SnowflakeIcon />)
    const svg = snowflake.querySelector("svg")
    expect(svg?.getAttribute("viewBox")).toBe("0 0 54.26 51.02")
    expect(svg?.querySelectorAll("path")).toHaveLength(2)
  })
})

describe("Salesforce brand mark", () => {
  it("renders the official Salesforce cloud logo", () => {
    const salesforce = renderIcon(<SalesforceIcon />)
    expect(salesforce.querySelector("svg > title")?.textContent).toBe(
      "Salesforce"
    )
    expect(salesforce.querySelector('[fill="#00A1E0"]')).not.toBeNull()
  })

  it.each([
    ["OAuth provider", providerIcons.salesforce],
    ["credential", secretIcons.salesforce],
  ])("maps the %s to the Salesforce mark", (_label, Icon) => {
    expect(svgTitle(<Icon />)).toBe("Salesforce")
  })
})

describe("1Password brand mark", () => {
  it("renders the official vector mark in its primary blue", () => {
    const onepassword = renderIcon(<OnePasswordIcon />)

    expect(onepassword.querySelector("svg > title")?.textContent).toBe(
      "1Password"
    )
    expect(onepassword.querySelector('[stop-color="#1D48F5"]')).not.toBeNull()
    expect(onepassword.querySelector("image")).toBeNull()
  })
})

describe("action namespace icons", () => {
  const cases: [namespace: string, title: string][] = [
    ["tools.databricks", "Databricks"],
    ["tools.databricks.jobs.run_job", "Databricks"],
    ["tools.databricks_sdk", "Databricks"],
    ["tools.databricks_sdk.call_method", "Databricks"],
    ["tools.1password", "1Password"],
    ["tools.1password.list_audit_events", "1Password"],
    ["tools.1password_sdk", "1Password"],
    ["tools.1password_sdk.call_method", "1Password"],
    ["tools.snowflake", "Snowflake"],
    ["tools.snowflake.execute_statement", "Snowflake"],
  ]

  it.each(cases)("maps %s to the %s mark", (namespace, title) => {
    expect(svgTitle(getIcon(namespace))).toBe(title)
  })

  it("falls back to a generic glyph for unregistered namespaces", () => {
    // Proves the assertions above are not satisfied by the generic fallback.
    expect(svgTitle(getIcon("tools.unregistered_vendor"))).toBeNull()
  })
})

describe("Zoom brand mark", () => {
  it("renders the official Zoom blue wordmark", () => {
    const zoom = renderIcon(<ZoomIcon />)
    expect(zoom.querySelector("svg > title")?.textContent).toBe("Zoom")
    expect(zoom.querySelector('[fill="#0B5CFF"]')).not.toBeNull()
  })

  it.each([
    ["tool namespace", UDFIcons["tools.zoom"]],
    ["OAuth provider", providerIcons.zoom],
    ["credential", secretIcons.zoom],
  ])("maps the %s to the Zoom mark", (_label, Icon) => {
    expect(svgTitle(<Icon />)).toBe("Zoom")
  })
})

describe("Fortinet registry icon mappings", () => {
  it.each(["tools.fortisiem", "tools.fortisiem.run_event_query"])(
    "renders the Fortinet mark for %s",
    (key) => {
      expect(svgTitle(getIcon(key))).toBe("Fortinet")
    }
  )

  it("renders the Fortinet mark for the fortisiem secret", () => {
    const Icon = secretIcons.fortisiem
    expect(svgTitle(<Icon />)).toBe("Fortinet")
  })
})

describe("Cribl registry icon mappings", () => {
  it.each(["tools.cribl", "tools.cribl.list_sources"])(
    "renders the Cribl mark for %s",
    (key) => {
      expect(svgTitle(getIcon(key))).toBe("Cribl")
    }
  )

  it("renders the Cribl mark for the cribl provider", () => {
    const Icon = providerIcons.cribl
    expect(svgTitle(<Icon />)).toBe("Cribl")
  })
})

describe("Sysdig registry icon mappings", () => {
  it.each(["tools.sysdig", "tools.sysdig.list_events"])(
    "renders the Sysdig mark for %s",
    (key) => {
      expect(svgTitle(getIcon(key))).toBe("Sysdig")
    }
  )

  it("renders the Sysdig mark for the sysdig provider", () => {
    const Icon = providerIcons.sysdig
    expect(svgTitle(<Icon />)).toBe("Sysdig")
  })

  it("registers the Sysdig MCP catalog icon", () => {
    expect(providerIcons.sysdig_mcp).toBeDefined()
  })
})

describe("Proofpoint registry icon mappings", () => {
  it.each([
    "tools.proofpoint_tap",
    "tools.proofpoint_threat_protection",
    "tools.proofpoint_tap.get_forensics",
    "tools.proofpoint_threat_protection.list_mail_bomb_events",
  ])("renders the Proofpoint mark for %s", (key) => {
    expect(svgTitle(getIcon(key))).toBe("Proofpoint")
  })

  it("renders the Proofpoint mark for the proofpoint_threat_protection provider", () => {
    const Icon = providerIcons.proofpoint_threat_protection
    expect(svgTitle(<Icon />)).toBe("Proofpoint")
  })

  it("renders the Proofpoint mark for the proofpoint_tap secret", () => {
    const Icon = secretIcons.proofpoint_tap
    expect(svgTitle(<Icon />)).toBe("Proofpoint")
  })
})

describe("Spur registry icon mappings", () => {
  it.each(["tools.spur", "tools.spur.lookup_ip"])(
    "renders the Spur mark for %s",
    (key) => {
      expect(svgTitle(getIcon(key))).toBe("Spur")
    }
  )

  it("renders the Spur mark for the spur secret", () => {
    const Icon = secretIcons.spur
    expect(svgTitle(<Icon />)).toBe("Spur")
  })
})

describe("Devin MCP catalog icon", () => {
  it("registers the Devin MCP catalog icon", () => {
    expect(providerIcons.devin_mcp).toBeDefined()
  })
})

describe("Socket MCP catalog icon", () => {
  it("resolves the Socket catalog slug to its icon", () => {
    expect(providerIcons.socket_mcp).toBeDefined()
    expect(getMcpProviderIconId("socket-mcp")).toBe("socket_mcp")
  })
})

describe("Deel icons", () => {
  it("resolves the Deel catalog slug to its icon", () => {
    expect(providerIcons.deel_mcp).toBeDefined()
    expect(getMcpProviderIconId("deel-mcp")).toBe("deel_mcp")
  })

  it("registers the Deel mark for actions and secrets", () => {
    const { container } = render(getIcon("tools.deel.list_people"))
    expect(container.innerHTML).toContain("fill-[#1B1B1B]")
    expect(secretIcons.deel).toBeDefined()
  })
})

describe("Swif registry icon mappings", () => {
  it.each(["tools.swif", "tools.swif.list_script_reports"])(
    "renders the Swif mark for %s",
    (key) => {
      expect(svgTitle(getIcon(key))).toBe("Swif")
    }
  )

  it("renders the Swif mark for the swif secret", () => {
    const Icon = secretIcons.swif
    expect(svgTitle(<Icon />)).toBe("Swif")
  })

  it("registers the Swif MCP catalog icon", () => {
    expect(providerIcons.swif_mcp).toBeDefined()
  })
})

describe("Push Security registry icon mappings", () => {
  it.each([
    "tools.push_security",
    "tools.push_security.get_control_configuration",
  ])("renders the Push Security mark for %s", (key) => {
    expect(svgTitle(getIcon(key))).toBe("Push Security")
  })

  it("renders the Push Security mark for the push_security secret", () => {
    const Icon = secretIcons.push_security
    expect(svgTitle(<Icon />)).toBe("Push Security")
  })
})

describe("Trend Micro registry icon mappings", () => {
  it.each([
    "tools.trend_vision_one",
    "tools.trend_vision_one.isolate_endpoints",
  ])("renders the Trend Micro mark for %s", (key) => {
    expect(svgTitle(getIcon(key))).toBe("Trend Micro")
  })

  it("renders the Trend Micro mark for the trend_vision_one secret", () => {
    const Icon = secretIcons.trend_vision_one
    expect(svgTitle(<Icon />)).toBe("Trend Micro")
  })
})

describe("Palo Alto Networks registry icon mappings", () => {
  it.each([
    "tools.pan_os",
    "tools.pan_strata",
    "tools.pan_prisma",
    "tools.pan_xsiam",
    "tools.pan_os.block_ip",
    "tools.pan_prisma.dismiss_alerts",
    "tools.pan_strata.push_candidate_config",
    "tools.pan_xsiam.search_cases",
  ])("renders the Palo Alto Networks mark for %s", (key) => {
    expect(svgTitle(getIcon(key))).toBe("Palo Alto Networks")
  })

  it("renders the Palo Alto Networks mark for the pan_strata provider", () => {
    const Icon = providerIcons.pan_strata
    expect(svgTitle(<Icon />)).toBe("Palo Alto Networks")
  })

  it.each(["pan_os", "pan_prisma", "pan_xsiam"] as const)(
    "renders the Palo Alto Networks mark for the %s secret",
    (name) => {
      const Icon = secretIcons[name]
      expect(svgTitle(<Icon />)).toBe("Palo Alto Networks")
    }
  )
})

describe("Atlassian Admin icon mappings", () => {
  it("renders the Atlassian mark for its tool namespace", () => {
    const Icon = UDFIcons["tools.atlassian_admin"]
    expect(svgTitle(<Icon />)).toBe("Atlassian")
  })

  it("renders the Atlassian mark for the atlassian_admin secret", () => {
    const Icon = secretIcons.atlassian_admin
    expect(svgTitle(<Icon />)).toBe("Atlassian")
  })
})

describe("OAuth provider and credential icons", () => {
  const providerCases: [providerId: string, title: string][] = [
    ["databricks", "Databricks"],
    ["snowflake", "Snowflake"],
  ]
  const secretCases: [secretName: string, title: string][] = [
    ...providerCases,
    ["onepassword", "1Password"],
    ["onepassword_events", "1Password"],
  ]

  it.each(providerCases)(
    "maps the %s provider to the %s mark",
    (providerId, title) => {
      const Icon = providerIcons[providerId]
      expect(Icon).toBeDefined()
      expect(svgTitle(<Icon />)).toBe(title)
    }
  )

  it.each(secretCases)(
    "maps the %s secret to the %s mark",
    (secretName, title) => {
      const Icon = secretIcons[secretName]
      expect(Icon).toBeDefined()
      expect(svgTitle(<Icon />)).toBe(title)
    }
  )
})

describe("Google Vault icons", () => {
  it("maps the google_vault provider to the Google Vault mark", () => {
    const Icon = providerIcons.google_vault
    expect(Icon).toBeDefined()
    expect(svgTitle(<Icon />)).toBe("Google Vault")
  })

  it("maps the tools.google_vault namespace to the Google Vault mark", () => {
    expect(svgTitle(getIcon("tools.google_vault"))).toBe("Google Vault")
  })
})

describe("icon source identities", () => {
  it.each([
    "tools.slack_sdk",
    "tools.slack_blocks",
    "tools.slack.post_message",
    "internal.slack.post_message",
  ])("shares the Slack icon with %s", (key) => {
    expect(getIconSource(key)).toBe(getIconSource("tools.slack"))
  })

  it.each([
    ["core.sql", "core.duckdb"],
    ["tools.emailrep", "tools.sublime"],
  ])("shares the icon source for %s and %s", (first, second) => {
    expect(getIconSource(first)).toBe(getIconSource(second))
  })

  it("distinguishes unrelated icons", () => {
    expect(getIconSource("tools.slack")).not.toBe(getIconSource("tools.jira"))
  })

  it("shares catalog icons and resolves their action keys", () => {
    expect(getIconSource("tools.crowdstrike")).toBe(
      getIconSource("tools.falconpy.call_method")
    )
    expect(getIconSource("tools.crowdstrike")).not.toBe(
      getIconSource("tools.splunk")
    )
  })

  it("reuses the OpenCTI catalog mark for actions and secrets", () => {
    const catalogIcon = getIconSource("tools.opencti")
    expect(catalogIcon).toBe(getIconSource("tools.opencti.list_indicators"))
    expect(catalogIcon).not.toBe(getIconSource("tools"))
    expect(providerIcons.opencti_mcp).toBeDefined()
    expect(secretIcons.opencti).toBeDefined()
  })

  it("reuses the Coralogix catalog mark for actions, provider, and secrets", () => {
    const catalogIcon = getIconSource("tools.coralogix")
    expect(catalogIcon).toBe(getIconSource("tools.coralogix.query_dataprime"))
    expect(catalogIcon).not.toBe(getIconSource("tools"))
    expect(providerIcons.coralogix).toBeDefined()
    expect(providerIcons.coralogix_mcp).toBeDefined()
    expect(secretIcons.coralogix).toBeDefined()
  })

  it("reuses the incident.io catalog mark for actions and secrets", () => {
    const catalogIcon = getIconSource("tools.incident_io")
    expect(catalogIcon).toBe(getIconSource("tools.incident_io.list_incidents"))
    expect(catalogIcon).not.toBe(getIconSource("tools"))
    expect(secretIcons.incident_io).toBeDefined()
    expect(secretIcons.incident_io_alert_source).toBeDefined()
  })

  it("resolves Lucide icons and generic fallbacks consistently", () => {
    expect(getIconSource("tools.abuseipdb.check_ip")).toBe(
      getIconSource("tools.abuseipdb")
    )
    expect(getIconSource("tools.abuseipdb")).not.toBe(
      getIconSource("tools.anyrun")
    )
    expect(getIconSource("unknown.action")).toBe(getIconSource("unknown"))
    expect(getIconSource("tools.unknown")).toBe(getIconSource("tools"))
  })
})

describe("model provider icons", () => {
  it.each([
    ["anthropic", "anthropic"],
    ["azure_ai", "microsoft"],
    ["azure_openai", "microsoft"],
    ["bedrock", "amazon-bedrock"],
    ["gemini", "google"],
    ["vertex_ai", "google"],
    ["mistral", "mistral"],
    ["openai", "openai"],
    ["litellm", "litellm"],
    ["ollama", "ollama"],
    ["openrouter", "openrouter"],
    ["vllm", "vllm"],
    ["unknown", "custom"],
    ["", "custom"],
  ])("maps %s to %s", (provider, iconId) => {
    expect(getModelProviderIconId(provider)).toBe(iconId)
  })
})

describe("Core and AI action icon mappings", () => {
  it.each([
    ["ai.action", "sparkles"],
    ["ai.skill.list_skills", "sparkles"],
    ["ai.agent", "mouse-pointer-click"],
    ["ai.agent.list_presets", "mouse-pointer-click"],
    ["ai.preset_agent", "mouse-pointer-click"],
  ])("renders %s with the primary %s icon", (action, icon) => {
    const container = renderIcon(getIcon(action))
    expect(container.firstElementChild).toHaveClass("bg-primary/10")
    expect(container.firstElementChild).toHaveClass("text-primary")
    expect(container.querySelector(`svg.lucide-${icon}`)).not.toBeNull()
  })

  it("keeps the Slack mark for ai.slackbot", () => {
    expect(getIconSource("ai.slackbot")).not.toBe(getIconSource("ai.action"))
  })

  it.each([
    ["trigger", "zap", "bg-yellow-500/10"],
    ["core.http_poll", "timer", "bg-emerald-500/10"],
    ["core.require", "list-checks", "bg-amber-500/10"],
    ["core.grpc.request", "network", "bg-cyan-500/10"],
    ["core.ssh.execute_command", "square-terminal", "bg-slate-500/10"],
    ["core.loop.start", "iteration-cw", "bg-orange-500/10"],
    ["core.loop.end", "circle-stop", "bg-orange-500/10"],
    ["core.cases.create_case", "shield-plus", "bg-rose-500/10"],
    ["core.cases.update_case", "square-pen", "bg-rose-500/10"],
    ["core.cases.create_comment", "message-circle-plus", "bg-rose-500/10"],
    ["core.cases.update_comment", "message-circle-more", "bg-rose-500/10"],
    ["core.cases.delete_comment", "message-circle-x", "bg-rose-500/10"],
    ["unknown.namespace.action", "box", "bg-muted"],
  ])("renders %s with the %s icon", (action, icon, fill) => {
    const container = renderIcon(getIcon(action))
    expect(container.querySelector(`svg.lucide-${icon}`)).not.toBeNull()
    expect(container.firstElementChild).toHaveClass(fill)
  })

  it("renders the HTTP icon for core.http_paginate", () => {
    const container = renderIcon(getIcon("core.http_paginate"))
    expect(container.querySelector("svg.lucide-globe")).not.toBeNull()
    expect(container.firstElementChild).toHaveClass("bg-emerald-500/10")
  })
})

describe("SecretIcon integration fallbacks", () => {
  function svgMarkup(element: JSX.Element): string | undefined {
    return renderIcon(element).querySelector("svg")?.outerHTML
  }

  it.each([
    ["virustotal", [], "tools.virustotal"],
    ["gitlab", [], "tools.gitlab"],
    ["aws", ["tools.aws_boto3.call_api"], "tools.aws_boto3"],
    ["wazuh_wui", ["tools.wazuh.run_rootcheck"], "tools.wazuh"],
  ])(
    "renders the %s secret with its integration icon",
    (secretName, actions, iconKey) => {
      expect(
        svgMarkup(<SecretIcon secretName={secretName} actions={actions} />)
      ).toBe(svgMarkup(getIcon(iconKey)))
    }
  )

  it("renders the OpenSearch mark for the opensearch secret", () => {
    expect(svgTitle(<SecretIcon secretName="opensearch" />)).toBe("OpenSearch")
  })

  it("ignores generic namespace icons for core secrets", () => {
    const container = renderIcon(
      <SecretIcon secretName="ssh" actions={["core.ssh.execute_command"]} />
    )
    expect(container.querySelector("svg.lucide-key-round")).not.toBeNull()
  })

  it("prefers dedicated secret badges over action icons", () => {
    expect(svgMarkup(<SecretIcon secretName="slack" />)).toBe(
      svgMarkup(secretIcons.slack({}))
    )
  })
})

describe("Okta secret icon", () => {
  it("renders the Okta mark for the okta secret", () => {
    const Icon = secretIcons.okta
    expect(svgTitle(<Icon />)).toBe("Okta")
  })
})

describe("Exabeam and LogRhythm icons", () => {
  it("renders the Exabeam catalog mark for exabeam-mcp, tools.logrhythm, and logrhythm secret", () => {
    expect(getMcpProviderIconId("exabeam-mcp")).toBe("exabeam_mcp")
    const McpIcon = providerIcons.exabeam_mcp
    expect(McpIcon).toBeDefined()

    const mcpIcon = renderIcon(<McpIcon />)
    const toolIcon = renderIcon(getIcon("tools.logrhythm.list_alarms"))
    const secretIcon = renderIcon(<SecretIcon secretName="logrhythm" />)

    expect(mcpIcon.querySelector("image")?.getAttribute("href")).toMatch(
      /^data:image\/svg\+xml;base64,/
    )
    expect(toolIcon.querySelector("image")?.getAttribute("href")).toBe(
      mcpIcon.querySelector("image")?.getAttribute("href")
    )
    expect(secretIcon.querySelector("image")?.getAttribute("href")).toBe(
      mcpIcon.querySelector("image")?.getAttribute("href")
    )
  })
})
