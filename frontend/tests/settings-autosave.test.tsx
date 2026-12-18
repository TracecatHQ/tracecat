import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { WorkspaceRead } from "@/client"
import { OrgSettingsAppForm } from "@/components/organization/org-settings-app"
import { WorkspaceFilesSettings } from "@/components/settings/workspace-files-settings"
import { WorkspaceGeneralSettings } from "@/components/settings/workspace-general-settings"
import { WorkspaceRuntimeSettings } from "@/components/settings/workspace-runtime-settings"
import { useOrgAppSettings, useWorkspaceSettings } from "@/lib/hooks"

jest.mock("@/lib/hooks", () => ({
  useOrgAppSettings: jest.fn(),
  useWorkspaceSettings: jest.fn(),
}))

const workspace: WorkspaceRead = {
  id: "workspace-id",
  organization_id: "organization-id",
  name: "Example workspace",
}

const updateWorkspace = jest.fn()
const updateAppSettings = jest.fn()

beforeEach(() => {
  jest.clearAllMocks()
  updateWorkspace.mockResolvedValue(workspace)
  updateAppSettings.mockResolvedValue(undefined)
  jest.mocked(useWorkspaceSettings).mockReturnValue({
    updateWorkspace,
    isUpdating: false,
    deleteWorkspace: jest.fn(),
    isDeleting: false,
  })
  jest.mocked(useOrgAppSettings).mockReturnValue({
    appSettings: {
      app_registry_validation_enabled: false,
      app_executions_query_limit: 100,
      app_workflow_export_enabled: true,
      app_create_workspace_on_register: false,
      app_action_form_mode_enabled: true,
    },
    appSettingsIsLoading: false,
    appSettingsError: null,
    updateAppSettings,
    updateAppSettingsIsPending: false,
    updateAppSettingsError: null,
  })
})

test("renames the workspace on blur with only the normalized name", async () => {
  const user = userEvent.setup()
  render(<WorkspaceGeneralSettings workspace={workspace} />)
  const name = screen.getByRole("textbox", { name: "Name" })
  await user.clear(name)
  await user.type(name, " Central operations ")
  expect(updateWorkspace).not.toHaveBeenCalled()
  await user.tab()
  expect(updateWorkspace).toHaveBeenCalledWith({ name: "Central operations" })
})

test("updates only the workflow timeout switch", async () => {
  const user = userEvent.setup()
  render(<WorkspaceRuntimeSettings workspace={workspace} />)
  await user.click(
    screen.getByRole("switch", { name: "Unlimited workflow timeout" })
  )
  expect(updateWorkspace).toHaveBeenCalledWith({
    settings: { workflow_unlimited_timeout_enabled: true },
  })
})

test("adds an attachment override on blur without changing unrelated settings", async () => {
  const user = userEvent.setup()
  render(<WorkspaceFilesSettings workspace={workspace} />)
  await user.type(
    screen.getByRole("textbox", { name: "Allowed file extensions" }),
    ".pdf"
  )
  expect(updateWorkspace).not.toHaveBeenCalled()
  await user.tab()
  expect(updateWorkspace).toHaveBeenCalledWith({
    settings: { allowed_attachment_extensions: [".pdf"] },
  })
})

test("applies the application setting switch without resubmitting other settings", async () => {
  const user = userEvent.setup()
  render(<OrgSettingsAppForm />)
  await user.click(screen.getByRole("switch", { name: "Workflow exports" }))
  expect(updateAppSettings).toHaveBeenCalledWith({
    requestBody: { app_workflow_export_enabled: false },
  })
})
