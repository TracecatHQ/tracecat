import { render, screen } from "@testing-library/react"
import type { RegistryActionReadMinimal } from "@/client"
import { WorkspaceActionsInventory } from "@/components/registry/workspace-actions-inventory"
import { useRegistryActions, useRegistryRepositories } from "@/lib/hooks"
import { QueryClient, QueryClientProvider } from "@/lib/query"

jest.mock("@tanstack/react-virtual", () => ({
  useVirtualizer: ({ count }: { count: number }) => ({
    getTotalSize: () => count * 40,
    getVirtualItems: () =>
      Array.from({ length: count }, (_, index) => ({
        index,
        key: index,
        size: 40,
        start: index * 40,
      })),
    measureElement: () => undefined,
  }),
}))
jest.mock("@/components/icons", () => ({ getIcon: () => null }))
jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => false,
}))
jest.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ user: null, userIsLoading: false, userError: null }),
}))
jest.mock("@/hooks/use-admin", () => ({
  useAdminRegistryStatus: () => ({ status: undefined, isLoading: false }),
}))
jest.mock("@/lib/hooks", () => ({
  useRegistryActions: jest.fn(),
  useRegistryRepositories: jest.fn(),
}))

function action(
  name: string,
  replacesBuiltin: boolean
): RegistryActionReadMinimal {
  return {
    id: name,
    name,
    description: `Runs ${name}`,
    namespace: "tools.acme",
    type: "udf",
    origin: "git+ssh://git@example.com/acme/custom-registry.git",
    default_title: name,
    action: `tools.acme.${name}`,
    replaces_builtin: replacesBuiltin,
  }
}

it("labels only custom actions that replace a built-in one", () => {
  jest.mocked(useRegistryActions).mockReturnValue({
    registryActions: [action("lookup", true), action("report", false)],
    registryActionsIsLoading: false,
    registryActionsError: null,
  } as unknown as ReturnType<typeof useRegistryActions>)
  jest.mocked(useRegistryRepositories).mockReturnValue({
    repos: [],
    reposIsLoading: false,
    reposError: null,
  } as unknown as ReturnType<typeof useRegistryRepositories>)

  render(
    <QueryClientProvider client={new QueryClient()}>
      <WorkspaceActionsInventory />
    </QueryClientProvider>
  )

  expect(screen.getByText("tools.acme.lookup")).toBeInTheDocument()
  expect(screen.getByText("tools.acme.report")).toBeInTheDocument()
  expect(screen.getAllByText("Replaces built-in")).toHaveLength(1)
})
