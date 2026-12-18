import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { PlatformRegistrySettings } from "@/components/admin/platform-registry-settings"
import { useAdminRegistrySettings } from "@/hooks/use-admin"

jest.mock("@/hooks/use-admin", () => ({
  useAdminRegistrySettings: jest.fn(),
}))

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({ setQueryData: jest.fn() }),
}))

test("keeps the package name returned by the server when a blank update does not clear it", async () => {
  const settings = { git_repo_package_name: "example_package" }
  const updateSettings = jest.fn().mockResolvedValue(settings)
  jest.mocked(useAdminRegistrySettings).mockReturnValue({
    settings,
    isLoading: false,
    error: null,
    updateSettings,
    updatePending: false,
  })

  const user = userEvent.setup()
  render(<PlatformRegistrySettings />)
  const packageName = screen.getByRole("textbox", { name: "Package name" })
  await user.clear(packageName)
  await user.keyboard("{Enter}")

  expect(updateSettings).toHaveBeenCalledWith({ git_repo_package_name: null })
  await waitFor(() => expect(packageName).toHaveValue("example_package"))
})
