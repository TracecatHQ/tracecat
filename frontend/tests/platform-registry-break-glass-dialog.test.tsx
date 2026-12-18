import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import {
  PlatformRegistryActionConfirmDialog,
  PlatformRegistryBreakGlassNotice,
} from "@/components/admin/platform-registry-break-glass-dialog"

const customRegistryHref = "/organization/settings/custom-registry"

beforeEach(() => window.sessionStorage.clear())

test("links to Custom registry and remembers Continue for this session", async () => {
  const user = userEvent.setup()
  const { unmount } = render(
    <PlatformRegistryBreakGlassNotice customRegistryHref={customRegistryHref} />
  )

  expect(
    screen.getByRole("alertdialog", { name: "Platform registry" })
  ).toBeVisible()
  expect(
    screen.getByRole("link", { name: "Go to Custom registry" })
  ).toHaveAttribute("href", customRegistryHref)
  await user.click(screen.getByRole("button", { name: "Continue" }))
  unmount()
  render(
    <PlatformRegistryBreakGlassNotice customRegistryHref={customRegistryHref} />
  )
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument()
})

test("cancel and confirm keep the action's existing behavior", async () => {
  const user = userEvent.setup()
  const onConfirm = jest.fn()
  const onOpenChange = jest.fn()
  render(
    <PlatformRegistryActionConfirmDialog
      open
      onOpenChange={onOpenChange}
      title="Sync platform repository?"
      description="Re-sync the built-in repository from upstream."
      confirmLabel="Sync repository"
      customRegistryHref={customRegistryHref}
      onConfirm={onConfirm}
    />
  )
  expect(
    screen.getByRole("alertdialog", { name: "Sync platform repository?" })
  ).toHaveAccessibleDescription(
    "Re-sync the built-in repository from upstream. Use Custom registry for routine changes."
  )
  expect(screen.getByRole("link", { name: "Custom registry" })).toHaveAttribute(
    "href",
    customRegistryHref
  )
  await user.click(screen.getByRole("button", { name: "Cancel" }))
  expect(onOpenChange).toHaveBeenCalledWith(false)
  expect(onConfirm).not.toHaveBeenCalled()
  await user.click(screen.getByRole("button", { name: "Sync repository" }))
  expect(onConfirm).toHaveBeenCalledTimes(1)
})
