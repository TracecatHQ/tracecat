import { render, screen } from "@testing-library/react"
import type { SlackChannelBotUdfAuthRead } from "@/client"
import {
  SlackChannelBotAuthAlert,
  slackChannelBotAuthLabel,
} from "@/components/workspaces/slack-channel-bot-auth-notice"

describe("slackChannelBotAuthLabel", () => {
  it("formats platform app with agent name", () => {
    const auth: SlackChannelBotUdfAuthRead = {
      bot_id: "bot-1",
      app_owner: "platform",
      status: "active",
      is_active: true,
      agent_preset_id: "preset-1",
      agent_name: "SOC Triage",
      provider_tenant_id: "T123",
    }
    expect(slackChannelBotAuthLabel(auth)).toBe(
      "Tracecat Slack app (SOC Triage)"
    )
  })

  it("formats custom app without agent name", () => {
    const auth: SlackChannelBotUdfAuthRead = {
      bot_id: "bot-2",
      app_owner: "workspace",
      status: "active",
      is_active: true,
      agent_preset_id: null,
      agent_name: null,
      provider_tenant_id: "T123",
    }
    expect(slackChannelBotAuthLabel(auth)).toBe("Custom Slack app")
  })
})

describe("SlackChannelBotAuthAlert", () => {
  it("renders notice and Channels link when active", () => {
    render(
      <SlackChannelBotAuthAlert
        workspaceId="ws-123"
        auth={{
          bot_id: "bot-1",
          app_owner: "platform",
          status: "active",
          is_active: true,
          agent_preset_id: "preset-1",
          agent_name: "SOC Triage",
          provider_tenant_id: "T123",
        }}
      />
    )
    expect(
      screen.getByText("Default environment set via Slack channel bot")
    ).toBeInTheDocument()
    const link = screen.getByRole("link", { name: /Manage in Channels/i })
    expect(link).toHaveAttribute("href", "/workspaces/ws-123/agents/channels")
  })

  it("renders nothing when inactive", () => {
    const { container } = render(
      <SlackChannelBotAuthAlert
        workspaceId="ws-123"
        auth={{
          bot_id: null,
          app_owner: null,
          status: null,
          is_active: false,
          agent_preset_id: null,
          agent_name: null,
          provider_tenant_id: null,
        }}
      />
    )
    expect(container).toBeEmptyDOMElement()
  })
})
