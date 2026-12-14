import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { createRef } from "react"
import { useForm } from "react-hook-form"
import {
  AgentModelCombobox,
  type EnabledModelOption,
} from "@/components/agents/agent-model-combobox"

import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
} from "@/components/ui/form"

const options: EnabledModelOption[] = [
  {
    catalogId: "catalog-one",
    sourceId: null,
    modelName: "model-one",
    modelProvider: "openai",
    iconId: "openai",
    displayName: "Model one",
    label: "Model one",
    metadata: "openai",
    sourceName: "OpenAI",
    sourceType: "platform",
    lifecycle: null,
    reasoningLevels: null,
  },
  {
    catalogId: "catalog-two",
    sourceId: "source-two",
    modelName: "model-two",
    modelProvider: "anthropic",
    iconId: "anthropic",
    displayName: "Model two",
    label: "Model two",
    metadata: "anthropic",
    sourceName: "Synthetic source",
    sourceType: "custom",
    lifecycle: null,
    reasoningLevels: null,
    baseUrl: "https://example.com/v1",
  },
]

it("matches saved models by catalog id before legacy fields", () => {
  render(
    <AgentModelCombobox
      options={options}
      value={{
        catalogId: "catalog-two",
        modelName: "model-one",
        modelProvider: "openai",
      }}
      onChange={jest.fn()}
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "Model twoSynthetic source"
  )
})

it("shows an unavailable saved value", () => {
  render(
    <AgentModelCombobox
      options={options}
      value={{ modelName: "removed", modelProvider: "openai" }}
      onChange={jest.fn()}
      unavailableLabel="Unavailable in this workspace"
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "openai / removedUnavailable in this workspace"
  )
})

it("searches and emits the selected model option", async () => {
  const user = userEvent.setup()
  const onChange = jest.fn()
  render(
    <AgentModelCombobox options={options} value={{}} onChange={onChange} />
  )
  await user.click(screen.getByRole("combobox"))
  await user.type(screen.getByPlaceholderText("Search models..."), "Synthetic")
  await user.click(screen.getByRole("option", { name: /Model two/ }))
  expect(onChange).toHaveBeenCalledWith(options[1])
})

it("shows deprecation notes and keeps retired models selectable", async () => {
  const user = userEvent.setup()
  const onChange = jest.fn()
  const lifecycleOptions: EnabledModelOption[] = [
    {
      ...options[0],
      lifecycle: {
        status: "deprecated",
        deprecated_on: "2026-09-30",
        retires_on: "2026-11-30",
        replacement: "model-two",
      },
    },
    {
      ...options[1],
      modelProvider: "openai",
      lifecycle: {
        status: "retired",
        retires_on: "2026-07-23",
        replacement: "model-one",
      },
    },
  ]
  render(
    <AgentModelCombobox
      options={lifecycleOptions}
      value={{ catalogId: "catalog-one" }}
      onChange={onChange}
    />
  )
  const trigger = screen.getByRole("combobox")
  expect(trigger).toHaveTextContent("Model one")
  expect(
    screen.getByTitle("Deprecated · retires Nov 30, 2026")
  ).toHaveTextContent("Deprecated")
  await user.click(trigger)
  expect(screen.getByRole("option", { name: /Model one/ })).toHaveTextContent(
    "Deprecated · retires Nov 30, 2026"
  )
  const retired = screen.getByRole("option", { name: /Model two/ })
  expect(retired).toHaveTextContent("Retired")
  expect(retired).not.toHaveTextContent("model-one")
  await user.click(retired)
  expect(onChange).toHaveBeenCalledWith(lifecycleOptions[1])
})

it("shows context-window warnings and keeps small-window models selectable", async () => {
  const user = userEvent.setup()
  const onChange = jest.fn()
  const warning = {
    max_input_tokens: 32_768,
    recommended_min_tokens: 64_000,
    message:
      "Model model-two has a 32,768-token context window, below the recommended 64,000-token minimum for agents.",
  }
  const warningOptions: EnabledModelOption[] = [
    { ...options[0], contextWindowWarning: null },
    { ...options[1], contextWindowWarning: warning },
  ]
  const { rerender } = render(
    <AgentModelCombobox
      options={warningOptions}
      value={{ catalogId: "catalog-one" }}
      onChange={onChange}
    />
  )
  expect(screen.getByRole("combobox")).not.toHaveTextContent("Small context")
  await user.click(screen.getByRole("combobox"))
  const smallOption = screen.getByRole("option", { name: /Model two/ })
  expect(smallOption).toHaveTextContent(
    "32,768 tokens · below 64,000 recommended"
  )
  await user.click(smallOption)
  expect(onChange).toHaveBeenCalledWith(warningOptions[1])

  rerender(
    <AgentModelCombobox
      options={warningOptions}
      value={{ catalogId: "catalog-two" }}
      onChange={onChange}
    />
  )
  expect(screen.getByTitle(warning.message)).toHaveTextContent("Small context")
})

it("forwards form control props and the ref to the trigger", () => {
  const ref = createRef<HTMLButtonElement>()
  function LabelledCombobox() {
    const form = useForm({ defaultValues: { model_name: "" } })
    return (
      <Form {...form}>
        <FormField
          control={form.control}
          name="model_name"
          render={() => (
            <FormItem>
              <FormLabel>Model</FormLabel>
              <FormControl>
                <AgentModelCombobox
                  ref={ref}
                  options={options}
                  value={{}}
                  onChange={jest.fn()}
                />
              </FormControl>
            </FormItem>
          )}
        />
      </Form>
    )
  }
  render(<LabelledCombobox />)
  const trigger = screen.getByRole("combobox")
  expect(screen.getByLabelText("Model")).toBe(trigger)
  expect(trigger).toHaveAttribute("aria-describedby")
  expect(trigger).toHaveAttribute("aria-invalid", "false")
  expect(ref.current).toBe(trigger)
})

it("shows the placeholder, not the unavailable state, until options load", () => {
  const value = { modelName: "model-one", modelProvider: "openai" }
  const { rerender } = render(
    <AgentModelCombobox
      options={[]}
      value={value}
      onChange={jest.fn()}
      loaded={false}
      placeholder="No enabled models"
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent("No enabled models")
  expect(screen.queryByText("Legacy")).not.toBeInTheDocument()
  rerender(
    <AgentModelCombobox
      options={[]}
      value={value}
      onChange={jest.fn()}
      loaded
      placeholder="No enabled models"
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "openai / model-oneLegacy"
  )
})

it.each(["Loading models...", "Failed to load models"])(
  "keeps a saved value visible beside '%s' when options are missing",
  (unverifiedLabel) => {
    const onChange = jest.fn()
    render(
      <AgentModelCombobox
        options={[]}
        value={{
          catalogId: "catalog-one",
          modelName: "model-one",
          modelProvider: "openai",
        }}
        onChange={onChange}
        loaded={false}
        unverifiedLabel={unverifiedLabel}
        placeholder="Select a model"
        unavailableLabel="Unavailable in this workspace"
      />
    )
    const trigger = screen.getByRole("combobox")
    expect(trigger).toHaveTextContent(`openai / model-one${unverifiedLabel}`)
    expect(trigger).not.toHaveTextContent("Select a model")
    expect(trigger).not.toHaveTextContent("Unavailable in this workspace")
    expect(trigger).not.toHaveTextContent("Legacy")
    expect(onChange).not.toHaveBeenCalled()
  }
)

it("ignores the unverified label once options have loaded", () => {
  render(
    <AgentModelCombobox
      options={options}
      value={{ modelName: "removed", modelProvider: "openai" }}
      onChange={jest.fn()}
      unverifiedLabel="Failed to load models"
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "openai / removedLegacy"
  )
})

it("titles the trigger and option names so truncated text stays readable", async () => {
  const user = userEvent.setup()
  render(
    <AgentModelCombobox
      options={options}
      value={{ catalogId: "catalog-one" }}
      onChange={jest.fn()}
    />
  )
  expect(screen.getByText("Model one")).toHaveAttribute("title", "Model one")
  await user.click(screen.getByRole("combobox"))
  expect(
    screen.getByRole("option", { name: /Model two/ }).querySelector("[title]")
  ).toHaveAttribute("title", "Model two")
})

it("matches a custom-source model by name and provider only when asked", () => {
  const value = { modelName: "model-two", modelProvider: "anthropic" }
  const { rerender } = render(
    <AgentModelCombobox options={options} value={value} onChange={jest.fn()} />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "anthropic / model-twoLegacy"
  )
  rerender(
    <AgentModelCombobox
      options={options}
      value={value}
      onChange={jest.fn()}
      matchAnySource
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "Model twoSynthetic source"
  )
})

it("does not match a stale catalog id by name in any source", () => {
  render(
    <AgentModelCombobox
      options={options}
      value={{
        catalogId: "catalog-removed",
        modelName: "model-one",
        modelProvider: "openai",
      }}
      onChange={jest.fn()}
      matchAnySource
      unavailableLabel="Unavailable in this workspace"
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "openai / model-oneUnavailable in this workspace"
  )
})

it("keeps rows that share a source, provider and name distinct", async () => {
  const user = userEvent.setup()
  const onChange = jest.fn()
  const organizationRow: EnabledModelOption = {
    ...options[0],
    catalogId: "catalog-organization",
    sourceType: "organization",
  }
  render(
    <AgentModelCombobox
      options={[options[0], organizationRow]}
      value={{ catalogId: "catalog-organization" }}
      onChange={onChange}
    />
  )
  await user.click(screen.getByRole("combobox"))
  const rows = screen.getAllByRole("option", { name: /Model one/ })
  expect(rows).toHaveLength(2)
  expect(rows[0]).toHaveAttribute("data-selected", "false")
  expect(rows[1]).toHaveAttribute("data-selected", "true")
  await user.click(rows[0])
  expect(onChange).toHaveBeenCalledWith(options[0])
})

it("highlights the selected model when the list is reopened", async () => {
  const user = userEvent.setup()
  render(
    <AgentModelCombobox
      options={options}
      value={{ catalogId: "catalog-two" }}
      onChange={jest.fn()}
    />
  )
  await user.click(screen.getByRole("combobox"))
  expect(screen.getByRole("option", { name: /Model two/ })).toHaveAttribute(
    "data-selected",
    "true"
  )
  expect(screen.getByRole("option", { name: /Model one/ })).toHaveAttribute(
    "data-selected",
    "false"
  )
})

it("shows Workspace default with the resolved model name and allows switching", async () => {
  const user = userEvent.setup()
  const onChange = jest.fn()
  const onSelectWorkspaceDefault = jest.fn()
  render(
    <AgentModelCombobox
      options={options}
      value={{}}
      onChange={onChange}
      allowWorkspaceDefault
      inheritDefaultModel
      defaultModelOption={options[0]}
      onSelectWorkspaceDefault={onSelectWorkspaceDefault}
      inline
    />
  )

  expect(screen.getByRole("combobox")).toHaveTextContent(
    "Workspace default (Model one)"
  )

  await user.click(screen.getByRole("combobox"))
  expect(
    screen.getByRole("option", { name: /Workspace default/ })
  ).toHaveAttribute("data-selected", "true")

  await user.click(screen.getByRole("option", { name: /Model two/ }))
  expect(onChange).toHaveBeenCalledWith(options[1])
})

it("shows Workspace default (not set) when no workspace default exists and can be selected", async () => {
  const user = userEvent.setup()
  const onSelectWorkspaceDefault = jest.fn()
  const { rerender } = render(
    <AgentModelCombobox
      options={options}
      value={{ catalogId: "catalog-one" }}
      onChange={jest.fn()}
      allowWorkspaceDefault
      inheritDefaultModel={false}
      defaultModelOption={null}
      onSelectWorkspaceDefault={onSelectWorkspaceDefault}
      inline
    />
  )

  await user.click(screen.getByRole("combobox"))
  await user.click(screen.getByRole("option", { name: /Workspace default/ }))
  expect(onSelectWorkspaceDefault).toHaveBeenCalledTimes(1)

  rerender(
    <AgentModelCombobox
      options={options}
      value={{}}
      onChange={jest.fn()}
      allowWorkspaceDefault
      inheritDefaultModel
      defaultModelOption={null}
      onSelectWorkspaceDefault={onSelectWorkspaceDefault}
      inline
    />
  )
  expect(screen.getByRole("combobox")).toHaveTextContent(
    "Workspace default (not set)"
  )
})

it("shows Workspace default (unavailable) when the org default is disabled here", () => {
  render(
    <AgentModelCombobox
      options={options}
      value={{}}
      onChange={jest.fn()}
      allowWorkspaceDefault
      inheritDefaultModel
      defaultModelOption={null}
      hasOrgDefault
      onSelectWorkspaceDefault={jest.fn()}
      inline
    />
  )

  expect(screen.getByRole("combobox")).toHaveTextContent(
    "Workspace default (unavailable)"
  )
})
