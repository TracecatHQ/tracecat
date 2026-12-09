/**
 * @jest-environment jsdom
 */

import { fireEvent, render, screen } from "@testing-library/react"
import {
  DeleteSecretAlertDialog,
  DeleteSecretAlertDialogTrigger,
} from "@/components/workspaces/delete-workspace-secret"
import type { WorkspaceSecretListItem } from "@/lib/hooks"

const mockDeleteSecretById = jest.fn()
let mockContentPackLoading = false
let mockContentPackError: Error | null = null

jest.mock("@/hooks/use-builtin-content-pack-enabled", () => ({
  useBuiltinContentPackEnabled: () => true,
}))

jest.mock("@/hooks/use-content-pack", () => ({
  useContentPack: () => ({
    contentPack: undefined,
    contentPackLoading: mockContentPackLoading,
    contentPackError: mockContentPackError,
  }),
}))

jest.mock("@/components/auth/scope-guard", () => ({
  useScopeCheck: () => true,
}))

jest.mock("@/lib/hooks", () => ({
  useWorkspaceSecrets: () => ({
    deleteSecretById: mockDeleteSecretById,
  }),
}))

jest.mock("@/providers/workspace-id", () => ({
  useWorkspaceId: () => "workspace-1",
}))

const secret = {
  id: "secret-1",
  name: "vendor",
  type: "custom",
  source: "local",
  environment: "default",
  keys: [],
} as WorkspaceSecretListItem

function renderDialog() {
  render(
    <DeleteSecretAlertDialog
      selectedSecret={secret}
      setSelectedSecret={jest.fn()}
    >
      <DeleteSecretAlertDialogTrigger asChild>
        <button type="button">Open secret deletion</button>
      </DeleteSecretAlertDialogTrigger>
    </DeleteSecretAlertDialog>
  )
  fireEvent.click(screen.getByRole("button", { name: "Open secret deletion" }))
}

describe("DeleteSecretAlertDialog", () => {
  beforeEach(() => {
    mockDeleteSecretById.mockReset().mockResolvedValue(undefined)
    mockContentPackLoading = false
    mockContentPackError = null
  })

  it("disables confirmation while the enabled content-pack query is loading", () => {
    mockContentPackLoading = true
    renderDialog()

    expect(screen.getByRole("button", { name: "Confirm" })).toBeDisabled()
  })

  it("allows deletion when advisory content-pack loading fails", () => {
    mockContentPackError = new Error("Unavailable")
    renderDialog()

    expect(screen.getByRole("button", { name: "Confirm" })).toBeEnabled()
  })
})
