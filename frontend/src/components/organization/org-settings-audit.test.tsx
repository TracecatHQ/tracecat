import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { AuditSettingsForm } from "@/components/organization/org-settings-audit"

jest.mock("@/components/editor/codemirror/code-editor", () => ({
  CodeEditor: ({
    value,
    onChange,
  }: {
    value: string
    onChange: (value: string) => void
  }) => (
    <textarea
      aria-label="Custom payload JSON"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}))

describe("AuditSettingsForm", () => {
  it("warns that saved headers are cleared when the webhook URL changes", async () => {
    const user = userEvent.setup()
    const updateAuditSettings = jest.fn(async () => undefined)
    const testAuditWebhook = jest.fn()

    render(
      <AuditSettingsForm
        auditSettings={{
          audit_webhook_url: "https://old.example.com/audit",
          audit_webhook_custom_header_names: ["Authorization"],
          audit_webhook_custom_payload_keys: [],
          audit_webhook_payload_attribute: null,
          audit_webhook_verify_ssl: true,
          decryption_failed_keys: [],
        }}
        auditSettingsIsLoading={false}
        auditSettingsError={null}
        updateAuditSettings={updateAuditSettings}
        updateAuditSettingsIsPending={false}
        revealCustomPayload={jest.fn(async () => null)}
        revealCustomPayloadIsPending={false}
        testAuditWebhook={testAuditWebhook}
        testAuditWebhookIsPending={false}
      />
    )

    await user.click(screen.getByRole("button", { name: "Update" }))

    expect(
      screen.queryByText(
        "Changing the URL clears saved headers; enter them again."
      )
    ).not.toBeInTheDocument()
    expect(screen.getByText("Authorization")).toBeInTheDocument()

    const urlInput = screen.getByLabelText("Audit webhook URL")
    await user.clear(urlInput)
    await user.type(urlInput, "https://new.example.com/audit")

    expect(
      screen.getByText(
        "Changing the URL clears saved headers; enter them again."
      )
    ).toBeInTheDocument()
    expect(screen.queryByText("Authorization")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(() =>
      expect(updateAuditSettings).toHaveBeenCalledWith({
        requestBody: expect.objectContaining({
          audit_webhook_url: "https://new.example.com/audit",
          audit_webhook_custom_headers: null,
        }),
      })
    )
    expect(updateAuditSettings).toHaveBeenCalledWith({
      requestBody: expect.not.objectContaining({
        audit_webhook_custom_header_patch: expect.anything(),
      }),
    })
  })

  it("keeps explicitly entered header replacements when the URL changes afterwards", async () => {
    const user = userEvent.setup()
    const updateAuditSettings = jest.fn(async () => undefined)

    render(
      <AuditSettingsForm
        auditSettings={{
          audit_webhook_url: "https://old.example.com/audit",
          audit_webhook_custom_header_names: ["Authorization", "X-Tenant"],
          audit_webhook_custom_payload_keys: [],
          audit_webhook_payload_attribute: null,
          audit_webhook_verify_ssl: true,
          decryption_failed_keys: [],
        }}
        auditSettingsIsLoading={false}
        auditSettingsError={null}
        updateAuditSettings={updateAuditSettings}
        updateAuditSettingsIsPending={false}
        revealCustomPayload={jest.fn(async () => null)}
        revealCustomPayloadIsPending={false}
        testAuditWebhook={jest.fn()}
        testAuditWebhookIsPending={false}
      />
    )

    await user.click(screen.getByRole("button", { name: "Update" }))
    await user.click(screen.getAllByRole("button", { name: "Replace" })[0])
    await user.type(
      screen.getByLabelText("New value for Authorization"),
      "Bearer fresh-token"
    )

    const urlInput = screen.getByLabelText("Audit webhook URL")
    await user.clear(urlInput)
    await user.type(urlInput, "https://new.example.com/audit")

    expect(screen.getByDisplayValue("Authorization")).toBeInTheDocument()
    expect(screen.queryByText("X-Tenant")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(() =>
      expect(updateAuditSettings).toHaveBeenCalledWith({
        requestBody: expect.objectContaining({
          audit_webhook_url: "https://new.example.com/audit",
          audit_webhook_custom_headers: {
            Authorization: "Bearer fresh-token",
          },
        }),
      })
    )
  })
})
