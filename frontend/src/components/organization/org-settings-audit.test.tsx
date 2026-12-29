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
  it("warns that saved headers are cleared when the webhook URL changes or is emptied", async () => {
    const user = userEvent.setup()
    const updateAuditSettings = jest.fn(async () => undefined)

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
        testAuditWebhook={jest.fn()}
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

    expect(
      screen.getByText("Saving without a URL clears custom headers too.")
    ).toBeInTheDocument()
    expect(screen.queryByText("Authorization")).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Add header" })
    ).not.toBeInTheDocument()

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

  it("keeps replaced headers on a changed URL and preserves removals on return", async () => {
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
    await user.click(screen.getByRole("button", { name: "Remove X-Tenant" }))
    expect(screen.getByText("Removed on save")).toBeInTheDocument()

    const urlInput = screen.getByLabelText("Audit webhook URL")
    await user.clear(urlInput)
    await user.type(urlInput, "https://new.example.com/audit")

    // Replaced header remains as a fixed-name input; untouched/removed rows hide.
    expect(screen.getByText("Authorization")).toBeInTheDocument()
    expect(screen.getByLabelText("New value for Authorization")).toHaveValue(
      "Bearer fresh-token"
    )
    expect(screen.queryByText("X-Tenant")).not.toBeInTheDocument()

    // Returning to the saved URL restores the pending removal and replacement.
    await user.clear(urlInput)
    await user.type(urlInput, "https://old.example.com/audit")
    expect(screen.getByText("Removed on save")).toBeInTheDocument()
    expect(screen.getByLabelText("New value for Authorization")).toHaveValue(
      "Bearer fresh-token"
    )

    // Switching again to the new URL and saving sends one full header map.
    await user.clear(urlInput)
    await user.type(urlInput, "https://new.example.com/audit")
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

  it("treats entering a URL as a change when the saved URL is empty with saved headers", async () => {
    const user = userEvent.setup()
    const updateAuditSettings = jest.fn(async () => undefined)

    render(
      <AuditSettingsForm
        auditSettings={{
          audit_webhook_url: null,
          audit_webhook_custom_header_names: ["Authorization"],
          audit_webhook_custom_payload_keys: [],
          audit_webhook_payload_attribute: null,
          audit_webhook_verify_ssl: true,
          decryption_failed_keys: ["audit_webhook_url"],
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

    await user.click(screen.getByRole("button", { name: "Connect" }))
    expect(
      screen.getByText("Saving without a URL clears custom headers too.")
    ).toBeInTheDocument()
    expect(screen.queryByText("Authorization")).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Add header" })
    ).not.toBeInTheDocument()

    await user.type(
      screen.getByLabelText("Audit webhook URL"),
      "https://new.example.com/audit"
    )
    expect(
      screen.getByText(
        "Changing the URL clears saved headers; enter them again."
      )
    ).toBeInTheDocument()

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

  it("hides the header editor on empty URL even with no saved headers and restores the draft", async () => {
    const user = userEvent.setup()

    render(
      <AuditSettingsForm
        auditSettings={{
          audit_webhook_url: null,
          audit_webhook_custom_header_names: [],
          audit_webhook_custom_payload_keys: [],
          audit_webhook_payload_attribute: null,
          audit_webhook_verify_ssl: true,
          decryption_failed_keys: [],
        }}
        auditSettingsIsLoading={false}
        auditSettingsError={null}
        updateAuditSettings={jest.fn(async () => undefined)}
        updateAuditSettingsIsPending={false}
        revealCustomPayload={jest.fn(async () => null)}
        revealCustomPayloadIsPending={false}
        testAuditWebhook={jest.fn()}
        testAuditWebhookIsPending={false}
      />
    )

    await user.click(screen.getByRole("button", { name: "Connect" }))
    expect(
      screen.getByText("Saving without a URL clears custom headers too.")
    ).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Add header" })
    ).not.toBeInTheDocument()

    const urlInput = screen.getByLabelText("Audit webhook URL")
    await user.type(urlInput, "https://new.example.com/audit")
    await user.click(screen.getByRole("button", { name: "Add header" }))
    await user.type(screen.getByLabelText("Header name"), "X-Api-Key")
    await user.type(screen.getByLabelText("Header value"), "secret-123")

    // Clearing the URL hides the editor with the disconnect line, preserving the draft.
    await user.clear(urlInput)
    expect(
      screen.getByText("Saving without a URL clears custom headers too.")
    ).toBeInTheDocument()
    expect(screen.queryByLabelText("Header name")).not.toBeInTheDocument()

    // Re-entering a URL brings the typed draft back.
    await user.type(urlInput, "https://new.example.com/audit")
    expect(screen.getByLabelText("Header name")).toHaveValue("X-Api-Key")
    expect(screen.getByLabelText("Header value")).toHaveValue("secret-123")
  })

  it("ignores inherited property names in header drafts and preserves __proto__ entries", async () => {
    const user = userEvent.setup()
    const updateAuditSettings = jest.fn<
      Promise<unknown>,
      [
        {
          requestBody: {
            audit_webhook_custom_headers?: Record<string, string> | null
          }
        },
      ]
    >(async () => undefined)

    render(
      <AuditSettingsForm
        auditSettings={{
          audit_webhook_url: "https://old.example.com/audit",
          audit_webhook_custom_header_names: ["constructor"],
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
    expect(screen.getByText("Saved")).toBeInTheDocument()

    const urlInput = screen.getByLabelText("Audit webhook URL")
    await user.clear(urlInput)
    await user.type(urlInput, "https://new.example.com/audit")
    expect(screen.queryByText("constructor")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Add header" }))
    await user.type(screen.getByLabelText("Header name"), "__proto__")
    await user.type(screen.getByLabelText("Header value"), "val")
    await user.click(screen.getByRole("button", { name: "Save changes" }))

    await waitFor(() => expect(updateAuditSettings).toHaveBeenCalledTimes(1))
    const sent =
      updateAuditSettings.mock.calls[0]?.[0]?.requestBody
        .audit_webhook_custom_headers
    expect(sent).toBeTruthy()
    expect(sent && Object.hasOwn(sent, "__proto__")).toBe(true)
    expect(sent?.["__proto__"]).toBe("val")
  })
})
