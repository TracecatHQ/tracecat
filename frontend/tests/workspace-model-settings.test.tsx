/**
 * @jest-environment jsdom
 */

import { render, screen } from "@testing-library/react"
import type { ReactNode } from "react"
import {
  getWorkspaceModelAccess,
  getWorkspaceModels,
  listCatalog,
  listEnabledModels,
  type WorkspaceAgentModelListResponse,
  type WorkspaceRead,
} from "@/client"
import { WorkspaceModelSettings } from "@/components/settings/workspace-model-settings"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@/client", () => ({
  ...jest.requireActual("@/client"),
  getWorkspaceModels: jest.fn(),
  getWorkspaceModelAccess: jest.fn(),
  listCatalog: jest.fn(),
  listEnabledModels: jest.fn(),
}))

jest.mock("@/components/ui/scroll-area", () => ({
  ScrollArea: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))

const WORKSPACE = { id: "workspace-1", name: "SecOps" } as WorkspaceRead

const MODELS: WorkspaceAgentModelListResponse = {
  default_catalog_id: "catalog-one",
  items: [
    {
      id: "catalog-one",
      custom_provider_id: null,
      organization_id: null,
      model_provider: "openai",
      model_name: "model-one",
      model_metadata: {},
    },
    {
      id: "catalog-two",
      custom_provider_id: "provider-1",
      organization_id: "org-1",
      model_provider: "custom-model-provider",
      model_name: "model-two",
      model_metadata: {},
      custom_provider_name: "Synthetic gateway",
    },
  ],
} as WorkspaceAgentModelListResponse

function renderSettings() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={queryClient}>
      <WorkspaceModelSettings workspace={WORKSPACE} />
    </QueryClientProvider>
  )
}

beforeEach(() => {
  jest.clearAllMocks()
  jest.mocked(getWorkspaceModels).mockResolvedValue(MODELS)
})

it("lists only this workspace's models, read-only, without org-wide candidates", async () => {
  // Org-wide candidate lists would name models other workspaces can use.
  renderSettings()

  expect(await screen.findByText("model-two")).toBeInTheDocument()
  expect(screen.getByText("Synthetic gateway")).toBeInTheDocument()
  expect(screen.getByText("OpenAI · Default")).toBeInTheDocument()
  expect(screen.queryByRole("switch")).not.toBeInTheDocument()
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument()
  expect(screen.queryByRole("button")).not.toBeInTheDocument()

  expect(getWorkspaceModels).toHaveBeenCalledWith({
    workspaceId: "workspace-1",
  })
  expect(getWorkspaceModelAccess).not.toHaveBeenCalled()
  expect(listCatalog).not.toHaveBeenCalled()
  expect(listEnabledModels).not.toHaveBeenCalled()
})
