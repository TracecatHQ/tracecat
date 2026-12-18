import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { ReactNode } from "react"
import {
  adminCreateTier,
  adminDeleteTier,
  adminGetOrganization,
  adminGetOrgTier,
  adminGetTier,
  adminListTiers,
  adminUpdateOrgTier,
  adminUpdateTier,
  featureFlagsGetFeatureFlags,
  type OrganizationTierRead,
  type tracecat_ee__admin__organizations__schemas__OrgRead as OrgRead,
  type TierRead,
} from "@/client"
import { AdminOrgTierDialog } from "@/components/admin/admin-org-tier-dialog"
import { AdminTierEditDialog } from "@/components/admin/admin-tier-edit-dialog"
import { AdminTiersTable } from "@/components/admin/admin-tiers-table"
import { CreateTierDialog } from "@/components/admin/create-tier-dialog"
import { PAGE_TABLE_ACTION_CELL_GUTTER_CLASS } from "@/components/page-toolbar"
import { toast } from "@/components/ui/use-toast"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => {
  const actual = jest.requireActual("@/client")
  return {
    ...actual,
    adminListTiers: jest.fn(),
    adminGetTier: jest.fn(),
    adminCreateTier: jest.fn(),
    adminUpdateTier: jest.fn(),
    adminDeleteTier: jest.fn(),
    adminGetOrganization: jest.fn(),
    adminGetOrgTier: jest.fn(),
    adminUpdateOrgTier: jest.fn(),
    featureFlagsGetFeatureFlags: jest.fn(),
  }
})

let mockMultiTenant = true

jest.mock("@/lib/hooks", () => ({
  ...jest.requireActual("@/lib/hooks"),
  useAppInfo: () => ({ appInfo: { ee_multi_tenant: mockMultiTenant } }),
}))

jest.mock("@/components/ui/use-toast", () => ({
  ...jest.requireActual("@/components/ui/use-toast"),
  toast: jest.fn(),
}))

const api = {
  listTiers: jest.mocked(adminListTiers),
  getTier: jest.mocked(adminGetTier),
  createTier: jest.mocked(adminCreateTier),
  updateTier: jest.mocked(adminUpdateTier),
  deleteTier: jest.mocked(adminDeleteTier),
  getOrg: jest.mocked(adminGetOrganization),
  getOrgTier: jest.mocked(adminGetOrgTier),
  updateOrgTier: jest.mocked(adminUpdateOrgTier),
  getFeatureFlags: jest.mocked(featureFlagsGetFeatureFlags),
}

const ENTERPRISE_TIER: TierRead = {
  id: "tier-enterprise",
  display_name: "Enterprise",
  max_concurrent_workflows: null,
  max_action_executions_per_workflow: 50000,
  max_concurrent_actions: 200,
  max_concurrent_tool_calls: 50,
  max_concurrent_agent_turns: 20,
  api_rate_limit: 100,
  api_burst_capacity: 200,
  entitlements: {
    agent_addons: true,
    case_addons: true,
    git_sync: true,
  },
  is_default: false,
  sort_order: 1,
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
}

const STARTER_TIER: TierRead = {
  id: "tier-starter",
  display_name: "Starter",
  max_concurrent_workflows: null,
  max_action_executions_per_workflow: 10000,
  max_concurrent_actions: 20,
  max_concurrent_tool_calls: 10,
  max_concurrent_agent_turns: 5,
  api_rate_limit: 20,
  api_burst_capacity: 40,
  entitlements: {
    forms: true,
  },
  is_default: true,
  sort_order: 2,
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
}

const ORG_ALPHA: OrgRead = {
  id: "org-alpha",
  name: "Northwind SOC",
  slug: "northwind-soc",
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
}

const ORG_ALPHA_TIER: OrganizationTierRead = {
  id: "ot-alpha",
  organization_id: ORG_ALPHA.id,
  tier_id: STARTER_TIER.id,
  max_concurrent_workflows: null,
  max_action_executions_per_workflow: null,
  max_concurrent_actions: 60,
  max_concurrent_tool_calls: null,
  max_concurrent_agent_turns: null,
  api_rate_limit: 50,
  api_burst_capacity: null,
  entitlement_overrides: null,
  stripe_customer_id: null,
  stripe_subscription_id: null,
  expires_at: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  tier: STARTER_TIER,
}

function renderWithQuery(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>
  }
  return render(ui, { wrapper: Wrapper })
}

beforeEach(() => {
  jest.clearAllMocks()
  mockMultiTenant = true
})

describe("AdminTiersTable", () => {
  it("shows concurrency limit columns, org counts, feature counts, and flag-off banner", async () => {
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER, STARTER_TIER])
    api.getFeatureFlags.mockResolvedValue({ enabled_features: [] })

    renderWithQuery(
      <AdminTiersTable
        orgCountByTierId={
          new Map([
            [ENTERPRISE_TIER.id, 4],
            [STARTER_TIER.id, 12],
          ])
        }
        overrideOrgCountByTierId={new Map([[STARTER_TIER.id, 2]])}
      />
    )

    expect(
      await screen.findByText(
        "Concurrency limits are off. API rate limits remain enforced."
      )
    ).toBeInTheDocument()

    const enterpriseRow = screen.getByText("Enterprise").closest("tr")
    expect(enterpriseRow).not.toBeNull()
    expect(within(enterpriseRow as HTMLElement).getByText("200")).toBeVisible()
    expect(within(enterpriseRow as HTMLElement).getByText("50")).toBeVisible()
    expect(within(enterpriseRow as HTMLElement).getByText("20")).toBeVisible()

    await userEvent.click(
      within(enterpriseRow as HTMLElement).getByRole("button", {
        name: /3 of 21 features enabled on Enterprise/,
      })
    )
    expect(await screen.findByText("Enterprise features")).toBeInTheDocument()
    expect(screen.getByText("Agent Addons")).toBeInTheDocument()

    const starterRow = screen.getByText("Starter").closest("tr")
    expect(starterRow).toHaveTextContent(/12.*2 overrides/)
    const starterMenu = within(starterRow as HTMLElement).getByRole("button", {
      name: "Open menu for Starter",
    })
    expect(
      starterMenu.closest("td")?.querySelector(".flex.justify-end")
    ).toHaveClass(PAGE_TABLE_ACTION_CELL_GUTTER_CLASS)
  })

  it("hides the concurrency banner when workflow-concurrency-limits is enabled", async () => {
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER])
    api.getFeatureFlags.mockResolvedValue({
      enabled_features: ["workflow-concurrency-limits"],
    })

    renderWithQuery(<AdminTiersTable />)

    await screen.findByText("Enterprise")
    expect(
      screen.queryByText(
        "Concurrency limits are off. API rate limits remain enforced."
      )
    ).not.toBeInTheDocument()
  })

  it("sorts rows by clickable column headers and shows dash when org counts are unavailable", async () => {
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER, STARTER_TIER])
    api.getFeatureFlags.mockResolvedValue({
      enabled_features: ["workflow-concurrency-limits"],
    })

    renderWithQuery(<AdminTiersTable orgsUnavailable />)

    await screen.findByText("Enterprise")
    expect(screen.getAllByText("—")).toHaveLength(2)
    expect(
      screen.getByRole("button", { name: /Orgs, sorting unavailable/ })
    ).toBeDisabled()

    const actionsHeader = screen.getByRole("button", {
      name: "Sort by Actions",
    })
    await userEvent.click(actionsHeader)
    expect(actionsHeader).toHaveAttribute(
      "aria-label",
      "Actions, sorted ascending"
    )
    expect(actionsHeader.closest("th")).toHaveAttribute(
      "aria-sort",
      "ascending"
    )
    const rowsAsc = screen.getAllByRole("row").slice(1)
    expect(within(rowsAsc[0]).getByText("Starter")).toBeInTheDocument()
    expect(within(rowsAsc[1]).getByText("Enterprise")).toBeInTheDocument()

    await userEvent.click(actionsHeader)
    expect(actionsHeader).toHaveAttribute(
      "aria-label",
      "Actions, sorted descending"
    )
    expect(actionsHeader.closest("th")).toHaveAttribute(
      "aria-sort",
      "descending"
    )
    const rowsDesc = screen.getAllByRole("row").slice(1)
    expect(within(rowsDesc[0]).getByText("Enterprise")).toBeInTheDocument()
    expect(within(rowsDesc[1]).getByText("Starter")).toBeInTheDocument()
  })
})

describe("AdminTierEditDialog", () => {
  it("edits all lease limits, toggles Unlimited to null, rejects 0, and summarizes changes", async () => {
    api.getTier.mockResolvedValue(ENTERPRISE_TIER)
    api.updateTier.mockResolvedValue({
      ...ENTERPRISE_TIER,
      max_concurrent_actions: null,
      max_concurrent_tool_calls: 75,
      max_concurrent_agent_turns: 30,
    })

    renderWithQuery(
      <AdminTierEditDialog tierId={ENTERPRISE_TIER.id} orgCount={4} open />
    )

    expect(
      await screen.findByText("Enterprise · 4 organizations")
    ).toBeInTheDocument()
    expect(screen.getByText("No changes.")).toBeInTheDocument()

    // Reject 0 on tool calls and suppress misleading "-> Unlimited" summary
    const toolCallsInput = screen.getByLabelText("Concurrent tool calls")
    expect(toolCallsInput).toHaveAccessibleDescription(
      "Tool calls agents make at the same time."
    )
    await userEvent.clear(toolCallsInput)
    await userEvent.type(toolCallsInput, "0")
    expect(screen.queryByText(/→ Unlimited/)).not.toBeInTheDocument()
    expect(
      screen.getByText(
        "Enter a whole number of 1 or more for each limited field."
      )
    ).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    expect(
      await screen.findByText(
        "Enter a whole number of 1 or more, or enable Unlimited."
      )
    ).toBeInTheDocument()
    expect(api.updateTier).not.toHaveBeenCalled()

    // Set valid values and switch Actions to Unlimited
    await userEvent.clear(toolCallsInput)
    await userEvent.type(toolCallsInput, "75")

    const agentTurnsInput = screen.getByLabelText("Concurrent agent turns")
    await userEvent.clear(agentTurnsInput)
    await userEvent.type(agentTurnsInput, "30")

    const unlimitedActions = screen.getByRole("switch", {
      name: "Unlimited actions",
    })
    await userEvent.click(unlimitedActions)
    expect(screen.getByLabelText("Concurrent actions")).toBeDisabled()

    expect(screen.getByText(/applies to 4 organizations/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(() =>
      expect(api.updateTier).toHaveBeenCalledWith({
        tierId: ENTERPRISE_TIER.id,
        requestBody: expect.objectContaining({
          max_concurrent_actions: null,
          max_concurrent_tool_calls: 75,
          max_concurrent_agent_turns: 30,
          max_action_executions_per_workflow: 50000,
          api_rate_limit: 100,
          api_burst_capacity: 200,
        }),
      })
    )
  })

  it("displays and allows clearing a legacy max_concurrent_workflows value when present", async () => {
    const legacyTier: TierRead = {
      ...ENTERPRISE_TIER,
      max_concurrent_workflows: 25,
    }
    api.getTier.mockResolvedValue(legacyTier)
    api.updateTier.mockResolvedValue({
      ...legacyTier,
      max_concurrent_workflows: null,
    })

    renderWithQuery(<AdminTierEditDialog tierId={legacyTier.id} open />)

    expect(
      await screen.findByLabelText("Concurrent workflows (legacy)")
    ).toHaveValue(25)
    await userEvent.click(
      screen.getByRole("switch", { name: "Unlimited workflows (legacy)" })
    )
    expect(
      screen.getByLabelText("Concurrent workflows (legacy)")
    ).toBeDisabled()
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(() =>
      expect(api.updateTier).toHaveBeenCalledWith({
        tierId: legacyTier.id,
        requestBody: expect.objectContaining({
          max_concurrent_workflows: null,
        }),
      })
    )
  })
})

describe("CreateTierDialog", () => {
  it("submits tool-call and agent-turn limits alongside Unlimited defaults", async () => {
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER])
    api.createTier.mockResolvedValue({
      ...ENTERPRISE_TIER,
      id: "tier-new",
      display_name: "Pro",
    })

    renderWithQuery(<CreateTierDialog />)

    await userEvent.click(screen.getByRole("button", { name: "Create tier" }))
    await userEvent.type(
      await screen.findByPlaceholderText("Enterprise"),
      "Pro"
    )

    // Turn off Unlimited for tool calls and agent turns
    await userEvent.click(
      screen.getByRole("switch", { name: "Unlimited agent tool calls" })
    )
    await userEvent.type(screen.getByLabelText("Concurrent tool calls"), "25")

    await userEvent.click(
      screen.getByRole("switch", { name: "Unlimited agent turns" })
    )
    await userEvent.type(screen.getByLabelText("Concurrent agent turns"), "12")

    const dialog = screen.getByRole("dialog")
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Create tier" })
    )

    await waitFor(() =>
      expect(api.createTier).toHaveBeenCalledWith({
        requestBody: expect.objectContaining({
          display_name: "Pro",
          max_concurrent_actions: null,
          max_concurrent_tool_calls: 25,
          max_concurrent_agent_turns: 12,
        }),
      })
    )
  })
})

describe("AdminOrgTierDialog", () => {
  it("edits overrides inline, resets individual fields, and submits null to clear", async () => {
    api.getOrg.mockResolvedValue(ORG_ALPHA)
    api.getOrgTier.mockResolvedValue(ORG_ALPHA_TIER)
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER, STARTER_TIER])
    api.updateOrgTier.mockResolvedValue({
      ...ORG_ALPHA_TIER,
      max_concurrent_actions: null,
      max_concurrent_tool_calls: 35,
    })

    renderWithQuery(<AdminOrgTierDialog orgId={ORG_ALPHA.id} open />)

    expect(
      await screen.findByText("Northwind SOC · tier: Starter")
    ).toBeInTheDocument()
    expect(
      screen.getByText("2 overrides on this organization.")
    ).toBeInTheDocument()

    // Reset Concurrent actions to tier (null)
    const actionsRow = screen.getByText("Concurrent actions").closest("tr")
    await userEvent.click(
      within(actionsRow as HTMLElement).getByRole("button", {
        name: "Open menu",
      })
    )
    expect(
      screen.getByRole("menuitem", { name: "Reset to tier" })
    ).toBeVisible()
    await userEvent.keyboard("{Escape}")
    await userEvent.click(
      within(actionsRow as HTMLElement).getByRole("button", {
        name: "Reset to tier",
      })
    )

    // Add override for Concurrent tool calls
    const toolCallsRow = screen.getByText("Concurrent tool calls").closest("tr")
    await userEvent.click(
      within(toolCallsRow as HTMLElement).getByRole("button", {
        name: "Override",
      })
    )
    const toolCallsOverride = screen.getByLabelText(
      "Concurrent tool calls override"
    )
    await userEvent.clear(toolCallsOverride)
    await userEvent.type(toolCallsOverride, "35")

    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(() =>
      expect(api.updateOrgTier).toHaveBeenCalledWith({
        orgId: ORG_ALPHA.id,
        requestBody: {
          max_concurrent_actions: null,
          max_concurrent_tool_calls: 35,
        },
      })
    )
  })

  it("supports resetting all overrides at once", async () => {
    api.getOrg.mockResolvedValue(ORG_ALPHA)
    api.getOrgTier.mockResolvedValue(ORG_ALPHA_TIER)
    api.listTiers.mockResolvedValue([STARTER_TIER])
    api.updateOrgTier.mockResolvedValue({
      ...ORG_ALPHA_TIER,
      max_concurrent_actions: null,
      api_rate_limit: null,
    })

    renderWithQuery(<AdminOrgTierDialog orgId={ORG_ALPHA.id} open />)

    await screen.findByText("2 overrides on this organization.")
    await userEvent.click(
      screen.getByRole("button", { name: "Reset all to tier" })
    )
    expect(
      screen.getByText("No overrides on this organization.")
    ).toBeInTheDocument()

    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))
    await waitFor(() =>
      expect(api.updateOrgTier).toHaveBeenCalledWith({
        orgId: ORG_ALPHA.id,
        requestBody: {
          max_concurrent_actions: null,
          api_rate_limit: null,
        },
      })
    )
  })

  it("keeps unsaved override edits when queries refresh while the dialog is open", async () => {
    api.getOrg.mockResolvedValue(ORG_ALPHA)
    api.getOrgTier.mockResolvedValue(ORG_ALPHA_TIER)
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER, STARTER_TIER])

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    render(
      <QueryClientProvider client={client}>
        <AdminOrgTierDialog orgId={ORG_ALPHA.id} open />
      </QueryClientProvider>
    )

    const actionsOverride = await screen.findByLabelText(
      "Concurrent actions override"
    )
    await userEvent.clear(actionsOverride)
    await userEvent.type(actionsOverride, "99")

    api.getOrgTier.mockResolvedValue({
      ...ORG_ALPHA_TIER,
      max_concurrent_actions: 60,
    })
    await client.invalidateQueries({
      queryKey: ["admin", "organizations", ORG_ALPHA.id, "tier"],
    })

    expect(screen.getByLabelText("Concurrent actions override")).toHaveValue(99)
  })
})

describe("tier changes without multi-tenancy", () => {
  beforeEach(() => {
    mockMultiTenant = false
  })

  function expectLicenseToast() {
    expect(toast).toHaveBeenCalledTimes(1)
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Enterprise license required" })
    )
  }

  it("does not create a tier", async () => {
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER])

    renderWithQuery(<CreateTierDialog />)

    await userEvent.click(screen.getByRole("button", { name: "Create tier" }))
    await userEvent.type(
      await screen.findByPlaceholderText("Enterprise"),
      "Pro"
    )
    await userEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Create tier",
      })
    )

    await waitFor(expectLicenseToast)
    expect(api.createTier).not.toHaveBeenCalled()
  })

  it("does not update a tier", async () => {
    api.getTier.mockResolvedValue(ENTERPRISE_TIER)

    renderWithQuery(
      <AdminTierEditDialog tierId={ENTERPRISE_TIER.id} orgCount={4} open />
    )

    const toolCallsInput = await screen.findByLabelText("Concurrent tool calls")
    await userEvent.clear(toolCallsInput)
    await userEvent.type(toolCallsInput, "75")
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(expectLicenseToast)
    expect(api.updateTier).not.toHaveBeenCalled()
  })

  it("does not delete a tier", async () => {
    api.listTiers.mockResolvedValue([ENTERPRISE_TIER, STARTER_TIER])
    api.getFeatureFlags.mockResolvedValue({ enabled_features: [] })

    renderWithQuery(<AdminTiersTable />)

    await userEvent.click(
      await screen.findByRole("button", { name: "Open menu for Enterprise" })
    )
    await userEvent.click(
      await screen.findByRole("menuitem", { name: "Delete" })
    )
    await userEvent.click(
      within(await screen.findByRole("alertdialog")).getByRole("button", {
        name: "Delete",
      })
    )

    await waitFor(expectLicenseToast)
    expect(api.deleteTier).not.toHaveBeenCalled()
  })

  it("does not update an organization's tier or overrides", async () => {
    api.getOrg.mockResolvedValue(ORG_ALPHA)
    api.getOrgTier.mockResolvedValue(ORG_ALPHA_TIER)
    api.listTiers.mockResolvedValue([STARTER_TIER])

    renderWithQuery(<AdminOrgTierDialog orgId={ORG_ALPHA.id} open />)

    await screen.findByText("2 overrides on this organization.")
    await userEvent.click(
      screen.getByRole("button", { name: "Reset all to tier" })
    )
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(expectLicenseToast)
    expect(api.updateOrgTier).not.toHaveBeenCalled()
  })
})
