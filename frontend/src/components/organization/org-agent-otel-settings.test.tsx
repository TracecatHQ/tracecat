import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { OrgAgentOtelSettings } from "@/components/organization/org-agent-otel-settings"
import { useOrgAgentOtelSettings } from "@/hooks/use-org-agent-otel-settings"

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: jest.fn(),
}))

jest.mock("@/hooks/use-org-agent-otel-settings", () => ({
  useOrgAgentOtelSettings: jest.fn(),
}))

const updateAgentOtelSettings = jest.fn(async () => undefined)

function settingsWithEndpoint(endpoint: string) {
  return {
    agent_otel_config: {
      enabled: true,
      endpoint,
      metrics_enabled: true,
      logs_enabled: true,
      traces_enabled: false,
    },
  }
}

function mockSettingsHook(
  overrides: Partial<ReturnType<typeof useOrgAgentOtelSettings>> = {}
) {
  jest.mocked(useOrgAgentOtelSettings).mockReturnValue({
    agentOtelSettings: settingsWithEndpoint("https://collector.example.com"),
    agentOtelSettingsIsLoading: false,
    agentOtelSettingsError: null,
    updateAgentOtelSettings,
    updateAgentOtelSettingsIsPending: false,
    updateAgentOtelSettingsError: null,
    ...overrides,
  } as ReturnType<typeof useOrgAgentOtelSettings>)
}

describe("OrgAgentOtelSettings edit gating", () => {
  beforeEach(() => {
    jest.mocked(useScopeCheck).mockReturnValue(true)
    updateAgentOtelSettings.mockClear()
    mockSettingsHook()
  })

  it("disables saving when settings fail to load", () => {
    mockSettingsHook({
      agentOtelSettings: undefined,
      agentOtelSettingsError: new Error("Request failed"),
    })

    render(<OrgAgentOtelSettings />)

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load telemetry settings. Editing is disabled."
    )
    expect(
      screen.queryByRole("button", { name: "Save config" })
    ).not.toBeInTheDocument()
  })

  it("stays editable when a background refetch fails with retained data", async () => {
    const user = userEvent.setup()
    mockSettingsHook({
      agentOtelSettingsError: new Error("Request failed"),
    })

    render(<OrgAgentOtelSettings />)

    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    const telemetry = screen.getByRole("switch", {
      name: "Enable agent telemetry",
    })
    await waitFor(() => expect(telemetry).toBeChecked())
    expect(
      screen.queryByRole("button", { name: "Save config" })
    ).not.toBeInTheDocument()
    await user.click(telemetry)
    await waitFor(() =>
      expect(updateAgentOtelSettings).toHaveBeenCalledWith({
        requestBody: {
          agent_otel_config: expect.objectContaining({ enabled: false }),
        },
      })
    )
  })

  it("disables saving when settings return no data", () => {
    mockSettingsHook({ agentOtelSettings: undefined })

    render(<OrgAgentOtelSettings />)

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load telemetry settings. Editing is disabled."
    )
    expect(
      screen.queryByRole("button", { name: "Save config" })
    ).not.toBeInTheDocument()
  })

  it("renders settings read-only without the update scope", async () => {
    jest.mocked(useScopeCheck).mockReturnValue(false)

    render(<OrgAgentOtelSettings />)

    expect(
      screen.getByText("You do not have permission to update these settings.")
    ).toBeInTheDocument()
    await waitFor(() =>
      expect(
        screen.getByRole("switch", { name: "Enable agent telemetry" })
      ).toBeChecked()
    )
    expect(
      screen.getByRole("switch", { name: "Enable agent telemetry" })
    ).toBeDisabled()
    expect(
      screen.queryByRole("button", { name: "Save config" })
    ).not.toBeInTheDocument()
  })

  it("keeps controls editable with loaded settings and the update scope", async () => {
    render(<OrgAgentOtelSettings />)

    await waitFor(() =>
      expect(
        screen.getByRole("switch", { name: "Enable agent telemetry" })
      ).toBeChecked()
    )
    expect(
      screen.getByRole("switch", { name: "Enable agent telemetry" })
    ).toBeEnabled()
    expect(
      screen.queryByRole("button", { name: "Save config" })
    ).not.toBeInTheDocument()
  })
})

describe("OrgAgentOtelSettings server resync", () => {
  beforeEach(() => {
    jest.mocked(useScopeCheck).mockReturnValue(true)
    mockSettingsHook({
      agentOtelSettings: settingsWithEndpoint("old-collector"),
    })
  })

  it("adopts a changed server endpoint while the form is pristine", async () => {
    const { rerender } = render(<OrgAgentOtelSettings />)

    const endpoint = screen.getByLabelText("Collector endpoint")
    await waitFor(() => expect(endpoint).toHaveValue("old-collector"))

    mockSettingsHook({
      agentOtelSettings: settingsWithEndpoint("new-collector"),
    })
    rerender(<OrgAgentOtelSettings />)

    await waitFor(() => expect(endpoint).toHaveValue("new-collector"))
  })

  it("keeps unsaved edits when the server config changes", async () => {
    const user = userEvent.setup()
    const { rerender } = render(<OrgAgentOtelSettings />)

    const endpoint = screen.getByLabelText("Collector endpoint")
    await waitFor(() => expect(endpoint).toHaveValue("old-collector"))

    await user.clear(endpoint)
    await user.type(endpoint, "my-draft")
    expect(endpoint).toHaveValue("my-draft")

    mockSettingsHook({
      agentOtelSettings: settingsWithEndpoint("new-collector"),
    })
    rerender(<OrgAgentOtelSettings />)

    await waitFor(() => expect(endpoint).toHaveValue("my-draft"))
    await user.keyboard("{Escape}")
    expect(endpoint).toHaveValue("new-collector")
  })

  it("does not save an unchanged or invalid endpoint on blur", async () => {
    updateAgentOtelSettings.mockClear()
    const user = userEvent.setup()
    render(<OrgAgentOtelSettings />)
    const endpoint = screen.getByLabelText("Collector endpoint")
    await user.click(endpoint)
    await user.tab()
    expect(updateAgentOtelSettings).not.toHaveBeenCalled()

    await user.clear(endpoint)
    await user.type(endpoint, "invalid")
    await user.tab()
    expect(updateAgentOtelSettings).not.toHaveBeenCalled()
  })
})
describe("OrgAgentOtelSettings save reseed guard", () => {
  beforeEach(() => {
    jest.mocked(useScopeCheck).mockReturnValue(true)
    updateAgentOtelSettings.mockReset().mockResolvedValue(undefined)
    mockSettingsHook()
  })

  it("keeps submitted values pristine when the post-save refetch fails", async () => {
    // A failed refetch leaves pre-save data in the cache; its sig matches the
    // pre-save baseline, so the resync effect must not reseed over the save.
    const user = userEvent.setup()
    render(<OrgAgentOtelSettings />)

    const endpoint = screen.getByLabelText("Collector endpoint")
    await user.clear(endpoint)
    await user.type(endpoint, "https://new.example.com")
    await user.keyboard("{Enter}")

    await waitFor(() => expect(updateAgentOtelSettings).toHaveBeenCalled())
    expect(endpoint).toHaveValue("https://new.example.com")
    expect(updateAgentOtelSettings).toHaveBeenCalledTimes(1)
  })

  it("reverts an endpoint change after a rejected save", async () => {
    updateAgentOtelSettings.mockRejectedValueOnce(new Error("Request failed"))
    const user = userEvent.setup()
    render(<OrgAgentOtelSettings />)

    const endpoint = screen.getByLabelText("Collector endpoint")
    await user.clear(endpoint)
    await user.type(endpoint, "https://new.example.com")
    await user.tab()

    await waitFor(() =>
      expect(endpoint).toHaveValue("https://collector.example.com")
    )
    expect(updateAgentOtelSettings).toHaveBeenCalledTimes(1)
  })

  it("adopts the canonical post-save read when the refetch lands", async () => {
    const user = userEvent.setup()
    const { rerender } = render(<OrgAgentOtelSettings />)

    const endpoint = screen.getByLabelText("Collector endpoint")
    await user.clear(endpoint)
    await user.type(endpoint, "https://new.example.com")
    await user.keyboard("{Enter}")
    await waitFor(() => expect(updateAgentOtelSettings).toHaveBeenCalled())

    mockSettingsHook({
      agentOtelSettings: settingsWithEndpoint("https://new.example.com/"),
    })
    rerender(<OrgAgentOtelSettings />)

    await waitFor(() =>
      expect(endpoint).toHaveValue("https://new.example.com/")
    )
  })
})
