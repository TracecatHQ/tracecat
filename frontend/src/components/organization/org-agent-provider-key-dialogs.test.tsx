import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import type { ReactNode } from "react"
import type {
  AgentProviderKeyBindingRead,
  AgentProviderKeyRead,
} from "@/client"
import type { AgentCredentialsValues } from "@/components/organization/org-agent-credentials-dialog"
import {
  DeleteProviderKeyDialog,
  ProviderKeyDialog,
} from "@/components/organization/org-agent-provider-key-dialogs"

const mockUpdateKey = jest.fn()

jest.mock("@/client", () => ({
  updateAgentProviderKey: (...args: unknown[]) => mockUpdateKey(...args),
}))

jest.mock("@/lib/query", () => ({
  useQueryClient: () => ({ invalidateQueries: jest.fn() }),
}))

jest.mock("@/components/ui/use-toast", () => ({ toast: jest.fn() }))

jest.mock("@/components/ui/alert-dialog", () => {
  const Pass = ({ children }: { children?: ReactNode }) => <div>{children}</div>
  return {
    AlertDialog: Pass,
    AlertDialogAction: Pass,
    AlertDialogCancel: Pass,
    AlertDialogContent: Pass,
    AlertDialogDescription: Pass,
    AlertDialogFooter: Pass,
    AlertDialogHeader: Pass,
    AlertDialogTitle: Pass,
  }
})

jest.mock("@/components/ui/dialog", () => {
  const Pass = ({ children }: { children?: ReactNode }) => <div>{children}</div>
  return {
    Dialog: Pass,
    DialogBody: Pass,
    DialogContent: Pass,
    DialogDescription: Pass,
    DialogFooter: Pass,
    DialogHeader: Pass,
    DialogTitle: Pass,
  }
})

let mockSubmitted: AgentCredentialsValues
const SUBMITTED: AgentCredentialsValues = {
  credentials: { MISTRAL_API_KEY: "new-key", MISTRAL_API_BASE: "" },
  authMethod: "api_key",
}

// The real form is covered in its own test; this one submits fixed values.
jest.mock("@/components/organization/org-agent-credentials-dialog", () => ({
  AgentCredentialsForm: ({
    onSave,
  }: {
    onSave: (values: AgentCredentialsValues) => Promise<void>
  }) => (
    <button type="button" onClick={() => void onSave(mockSubmitted)}>
      Submit
    </button>
  ),
}))

function renderDialog(isCorrupted: boolean) {
  const providerKey: AgentProviderKeyRead = {
    id: "key-1",
    provider: "mistral",
    name: "SOC key",
    auth_method: "api_key",
    credential_keys: ["MISTRAL_API_KEY", "MISTRAL_API_BASE"],
    is_corrupted: isCorrupted,
    created_at: "",
    updated_at: "",
  }
  render(
    <ProviderKeyDialog
      open
      onOpenChange={jest.fn()}
      provider="mistral"
      providerLabel="Mistral"
      providerKey={providerKey}
      keyBindings={[]}
      names={{ workspaces: new Map(), presets: new Map() }}
    />
  )
}

describe("ProviderKeyDialog", () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockUpdateKey.mockResolvedValue({})
    mockSubmitted = SUBMITTED
  })

  it("repairs with only the values entered, leaving blank optional fields out", async () => {
    renderDialog(true)
    fireEvent.click(screen.getByRole("button", { name: "Submit" }))

    await waitFor(() => {
      expect(mockUpdateKey).toHaveBeenCalledWith({
        keyId: "key-1",
        requestBody: {
          name: "SOC key",
          auth_method: "api_key",
          credentials: { MISTRAL_API_KEY: "new-key" },
        },
      })
    })
  })

  it("never treats an all-blank repair as a rename", async () => {
    mockSubmitted = {
      ...SUBMITTED,
      credentials: { MISTRAL_API_KEY: "", MISTRAL_API_BASE: "" },
    }
    renderDialog(true)

    fireEvent.click(screen.getByRole("button", { name: "Submit" }))

    await waitFor(() =>
      expect(mockUpdateKey).toHaveBeenCalledWith({
        keyId: "key-1",
        requestBody: {
          name: "SOC key",
          auth_method: "api_key",
          credentials: {},
        },
      })
    )
  })

  it("edits with blank values so the stored ones are kept", async () => {
    renderDialog(false)
    fireEvent.click(screen.getByRole("button", { name: "Submit" }))

    await waitFor(() => {
      expect(mockUpdateKey).toHaveBeenCalledWith({
        keyId: "key-1",
        requestBody: {
          name: "SOC key",
          auth_method: "api_key",
          credentials: SUBMITTED.credentials,
        },
      })
    })
  })

  it("sends the values when a stored field was removed, even if the rest are blank", async () => {
    mockSubmitted = {
      credentials: { MISTRAL_API_KEY: "" },
      authMethod: "api_key",
    }
    renderDialog(false)
    fireEvent.click(screen.getByRole("button", { name: "Submit" }))

    await waitFor(() => {
      expect(mockUpdateKey).toHaveBeenCalledWith({
        keyId: "key-1",
        requestBody: {
          name: "SOC key",
          auth_method: "api_key",
          credentials: { MISTRAL_API_KEY: "" },
        },
      })
    })
  })
})

describe("DeleteProviderKeyDialog", () => {
  const providerKey: AgentProviderKeyRead = {
    id: "key-1",
    provider: "anthropic",
    name: "SOC key",
    auth_method: "api_key",
    credential_keys: ["ANTHROPIC_API_KEY"],
    is_corrupted: false,
    created_at: "",
    updated_at: "",
  }
  const binding = (
    id: string,
    presetId: string | null
  ): AgentProviderKeyBindingRead => ({
    id,
    key_id: "key-1",
    provider: "anthropic",
    preset_id: presetId,
    workspace_id: "ws-1",
    created_at: "",
  })
  const names = {
    workspaces: new Map([["ws-1", "Detection"]]),
    presets: new Map([["preset-1", "Triage agent"]]),
  }

  function renderDelete(keyBindings: AgentProviderKeyBindingRead[]) {
    render(
      <DeleteProviderKeyDialog
        open
        onOpenChange={jest.fn()}
        providerKey={providerKey}
        providerLabel="Anthropic"
        keyBindings={keyBindings}
        names={names}
        onDeleted={jest.fn()}
      />
    )
  }

  it("says the bound workspaces and presets are set to None, and lists them", () => {
    renderDelete([binding("b-1", null), binding("b-2", "preset-1")])

    expect(
      screen.getByText(
        "The workspaces and agent presets below will be set to None and won't use the organization's default Anthropic credentials. Agents that use this key may fail until an organization admin picks another key or the default."
      )
    ).toBeInTheDocument()
    expect(screen.getByText("Detection")).toBeInTheDocument()
    expect(screen.getByText("Triage agent")).toBeInTheDocument()
  })

  it("leaves the None sentence out when the key is not bound", () => {
    renderDelete([])

    expect(screen.queryByText(/will be set to None/)).toBeNull()
  })
})
