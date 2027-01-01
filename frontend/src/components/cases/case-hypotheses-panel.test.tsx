import { fireEvent, render, screen, within } from "@testing-library/react"
import type { CaseVerdict } from "@/client"
import { CaseHypothesesPanel } from "@/components/cases/case-hypotheses-panel"
import { TooltipProvider } from "@/components/ui/tooltip"
import {
  useCaseTriage,
  useCaseTriageToolCall,
  useTriageTargetCase,
} from "@/hooks/use-case-triage"

jest.mock("@/components/json-viewer", () => ({
  JsonViewWithControls: ({ src }: { src: unknown }) => (
    <pre>{JSON.stringify(src)}</pre>
  ),
}))

jest.mock("@/hooks/use-workspace", () => ({
  useWorkspaceMembers: () => ({
    members: [
      {
        user_id: "user-1",
        first_name: "Test",
        last_name: "Analyst",
        email: "analyst@example.com",
      },
    ],
  }),
}))
jest.mock("@/hooks/use-case-triage", () => ({
  useCaseTriage: jest.fn(),
  useCaseTriageToolCall: jest.fn(),
  useTriageTargetCase: jest.fn(() => ({ targetCase: undefined })),
  useCreateCaseHypothesis: () => ({
    createHypothesis: jest.fn(),
    isCreating: false,
  }),
  useMitreCatalog: () => ({ mitreCatalog: undefined }),
}))

const mockTriage = jest.mocked(useCaseTriage)
const mockToolCall = jest.mocked(useCaseTriageToolCall)
const mockTargetCase = jest.mocked(useTriageTargetCase)

function call(overrides: Record<string, unknown>) {
  return {
    id: "call-1",
    agent_session_id: "session-1",
    seq: 1,
    ref: "c1",
    tool_name: "tools.virustotal.lookup_domain",
    tool_kind: "registry_action",
    display_name: "Look up domain",
    integration: "VirusTotal",
    status: "completed",
    error: null,
    started_at: "2026-01-01T10:00:00Z",
    completed_at: "2026-01-01T10:00:01Z",
    duration_ms: 420,
    input: {
      path: "domain",
      label: "Domain",
      value: "evil.example",
      truncated: false,
      source: "fallback",
    },
    arguments_truncated: false,
    result_kind: "object",
    result_preview: "data",
    result_size: 1,
    result_columns: [],
    result_truncated: false,
    cited: true,
    ...overrides,
  }
}

const VT_CALL = call({})
const SCHEMA_CALL = call({
  id: "call-2",
  seq: 2,
  ref: "c2",
  tool_name: "internal.triage.describe_telemetry",
  tool_kind: "internal",
  display_name: "Describe telemetry",
  integration: null,
  input: null,
  result_preview: "3 columns",
  cited: false,
})

const TRIAGE = {
  case_id: "case-1",
  status: "completed",
  trigger: "case_created",
  run_count: 1,
  p_malicious_bps: 9480,
  confidence_bps: 9480,
  triage_verdict: "true_positive",
  summary: "The host reached a known bad domain.",
  auto_closed: false,
  error: null,
  hypotheses: [
    {
      id: "hyp-1",
      title: "C2 beacon",
      statement: "",
      explanation: "The host queried a known C2 domain.",
      kind: "malicious",
      status: "supported",
      source: "agent",
      mitre_tactic: "command_and_control",
      mitre_technique: "T1071",
      tool_calls: [
        {
          tool_call: VT_CALL,
          stance: "supports",
          input: {
            path: "domain",
            label: "IOC",
            value: "evil.example",
            truncated: false,
            source: "model",
          },
          result_summary: "61 engines flag the domain.",
          highlights: [
            {
              path: "data.attributes.last_analysis_stats.malicious",
              value: 61,
            },
          ],
        },
      ],
    },
    {
      id: "hyp-2",
      title: "Scanner noise",
      statement: "",
      explanation: "No scanner in the asset list.",
      kind: "benign",
      status: "refuted",
      source: "analyst",
      mitre_tactic: null,
      mitre_technique: null,
      tool_calls: [],
    },
  ],
  tool_calls: [VT_CALL, SCHEMA_CALL],
}

function setTriage(caseTriage: object | null) {
  mockTriage.mockReturnValue({
    caseTriage,
    caseTriageIsLoading: false,
    caseTriageError: null,
  } as ReturnType<typeof useCaseTriage>)
}

const onVerdictChange = jest.fn()

function renderPanel(verdict: CaseVerdict | null = "true_positive") {
  render(
    <TooltipProvider>
      <CaseHypothesesPanel
        caseId="case-1"
        workspaceId="workspace-1"
        verdict={verdict}
        onVerdictChange={onVerdictChange}
      />
    </TooltipProvider>
  )
}

function region(name: string) {
  return screen.getByRole("region", { name })
}

describe("CaseHypothesesPanel", () => {
  it("leads with the verdict, the chance malicious and the summary", () => {
    setTriage({ ...TRIAGE, time_to_verdict_seconds: 102 })
    renderPanel()

    const result = within(region("Triage result"))
    expect(
      result.getByRole("heading", { name: "True positive" })
    ).toBeInTheDocument()
    expect(result.getByText("94.8% chance malicious")).toBeInTheDocument()
    expect(
      result.getByText("The host reached a known bad domain.")
    ).toBeInTheDocument()
    expect(result.getByRole("status")).toHaveTextContent("Completed in 1m 42s")
    expect(result.queryByText("Changed by an analyst")).not.toBeInTheDocument()
  })

  it("shows names the agent put in backticks as code", () => {
    setTriage({ ...TRIAGE, summary: "The host `web-1` ran `a.exe --x`." })
    renderPanel()

    const summary = within(region("Triage result")).getByText(/^The host/)
    expect(summary).toHaveTextContent("The host web-1 ran a.exe --x.")
    expect(within(summary).getByText("a.exe --x").tagName).toBe("CODE")
  })

  it("says when an analyst changed the verdict", () => {
    setTriage(TRIAGE)
    renderPanel("benign")

    expect(screen.getByText("Changed by an analyst")).toBeInTheDocument()
  })

  it("shows a cited call as its stored input, summary and fields", () => {
    setTriage(TRIAGE)
    renderPanel()

    const detail = within(region("C2 beacon"))
    expect(detail.getByText("Look up domain")).toBeInTheDocument()
    expect(detail.getByText("VirusTotal")).toBeInTheDocument()
    expect(detail.getByText("IOC")).toBeInTheDocument()
    expect(detail.getByText("evil.example")).toBeInTheDocument()
    expect(detail.getByText("Supports")).toBeInTheDocument()
    expect(detail.getByText("61 engines flag the domain.")).toBeInTheDocument()
    expect(detail.getByText("malicious")).toBeInTheDocument()
    expect(detail.getByText("61")).toBeInTheDocument()
    expect(mockToolCall).not.toHaveBeenCalled()
  })

  it("reads the raw call only when it is opened", () => {
    mockToolCall.mockReturnValue({
      toolCall: {
        ...VT_CALL,
        arguments: { domain: "evil.example", verbose: true },
        result: { data: { id: "raw-result-id" } },
        result_truncated: true,
      },
      toolCallIsLoading: false,
      toolCallError: null,
    } as unknown as ReturnType<typeof useCaseTriageToolCall>)
    setTriage(TRIAGE)
    renderPanel()

    fireEvent.click(screen.getByRole("button", { name: "Raw call" }))

    const raw = within(region("Raw call c1"))
    expect(raw.getByText(/"verbose":true/)).toBeInTheDocument()
    expect(raw.getByText(/raw-result-id/)).toBeInTheDocument()
    expect(
      raw.getByText("Long values are cut to the stored size")
    ).toBeInTheDocument()
  })

  it("shows the error of a failed call", () => {
    const failed = call({
      status: "failed",
      error:
        "action.execution.failed: There was an error in the executor.\n\n\nBinder Error: no such column",
      result_preview: "Binder Error: no such column",
    })
    setTriage({
      ...TRIAGE,
      hypotheses: [
        {
          ...TRIAGE.hypotheses[0],
          tool_calls: [
            {
              tool_call: failed,
              stance: "supports",
              input: null,
              result_summary: failed.result_preview ?? "",
              highlights: [],
            },
          ],
        },
      ],
      tool_calls: [failed],
    })
    renderPanel()

    const detail = within(region("C2 beacon"))
    expect(
      detail.getByText("Failed: Binder Error: no such column")
    ).toBeInTheDocument()
    expect(detail.queryByText("Agent's reading")).not.toBeInTheDocument()
  })

  it("says when a hypothesis cites no tool call", () => {
    setTriage(TRIAGE)
    renderPanel()

    fireEvent.click(screen.getByRole("button", { name: /Scanner noise/ }))

    const detail = within(region("Scanner noise"))
    expect(
      detail.getByText("No tool call is cited for this hypothesis.")
    ).toBeInTheDocument()
    expect(detail.getByText("Added by an analyst")).toBeInTheDocument()
    expect(detail.getByText("Refuted")).toBeInTheDocument()
  })

  it("keeps the calls no hypothesis cites folded until opened", () => {
    setTriage(TRIAGE)
    renderPanel()

    const others = within(region("Other calls"))
    expect(others.queryByText("Describe telemetry")).not.toBeInTheDocument()

    fireEvent.click(others.getByRole("button", { name: /Other calls/ }))

    expect(others.getByText("Describe telemetry")).toBeInTheDocument()
    expect(others.queryByText("Look up domain")).not.toBeInTheDocument()
  })

  it("shows an empty state for a case that was never triaged", () => {
    setTriage(null)
    renderPanel()

    expect(screen.getByText("No hypotheses yet")).toBeInTheDocument()
    expect(
      screen.getByText("This case has not been triaged.")
    ).toBeInTheDocument()
  })

  it("says why a run failed and shows no verdict", () => {
    setTriage({
      ...TRIAGE,
      status: "failed",
      error: "No final answer",
      hypotheses: [],
      tool_calls: [],
    })
    renderPanel(null)

    const result = within(region("Triage result"))
    expect(result.getByRole("alert")).toHaveTextContent("No final answer")
    expect(
      result.getByRole("heading", { name: "No verdict" })
    ).toBeInTheDocument()
    expect(result.queryByText(/chance malicious/)).not.toBeInTheDocument()
  })

  it("says the agent is still working on a re-run", () => {
    setTriage({ ...TRIAGE, status: "running", run_count: 2 })
    renderPanel()

    expect(screen.getByRole("status")).toHaveTextContent(
      "Triage is running again"
    )
  })

  it("keeps the system's result line apart from the agent's reading", () => {
    const empty = call({ result_kind: "empty", result_preview: "No results" })
    setTriage({
      ...TRIAGE,
      hypotheses: [
        {
          ...TRIAGE.hypotheses[0],
          tool_calls: [
            {
              tool_call: empty,
              stance: "supports",
              question: "Is the domain known to be bad?",
              input: null,
              result_summary: "The domain is malicious.",
              highlights: [],
            },
          ],
        },
      ],
      tool_calls: [empty],
    })
    renderPanel()

    const detail = within(region("C2 beacon"))
    const row = (label: string) => detail.getByText(label).parentElement
    expect(row("Why it mattered")).toHaveTextContent(
      "Is the domain known to be bad?"
    )
    expect(row("Result")).toHaveTextContent(/No results$/)
    expect(row("Agent's reading")).toHaveTextContent("The domain is malicious.")
  })

  it("lists the recommended actions and the entities with their role", () => {
    setTriage({
      ...TRIAGE,
      recommended_actions: [
        { title: "Isolate the host", rationale: "It still beacons." },
        { title: "Reset the password", rationale: "" },
      ],
      entities: [
        {
          type: "host",
          value: "web-1",
          role: "affected",
          source: "payload",
          tool_call_id: null,
          part: null,
          path: "$.host",
        },
        {
          type: "domain",
          value: "evil.example",
          role: null,
          source: "tool_call",
          tool_call_id: VT_CALL.id,
          part: "arguments",
          path: "$.domain",
        },
      ],
    })
    renderPanel()

    const actions = within(region("Recommended actions"))
    expect(actions.getAllByRole("listitem")).toHaveLength(2)
    expect(actions.getByText("It still beacons.")).toBeInTheDocument()
    const [host, domain] = within(region("Entities")).getAllByRole("listitem")
    expect(host).toHaveTextContent("Hostweb-1Affected")
    expect(domain).toHaveTextContent("Domainevil.example")
    expect(domain).toHaveAttribute(
      "title",
      expect.stringContaining("From the arguments of Look up domain (c1)")
    )
  })

  it("warns about an unsupported, reopened or possibly injected verdict", () => {
    setTriage({
      ...TRIAGE,
      verdict_supported: false,
      reopened: true,
      injection_signals: ["role_switching"],
    })
    renderPanel()

    const notices = within(
      screen.getByRole("list", { name: "Verdict notices" })
    )
    expect(notices.getAllByRole("listitem")).toHaveLength(3)
    expect(
      notices.getByText(/No cited tool call backs this verdict/)
    ).toBeInTheDocument()
    expect(notices.getByText(/opened it again/)).toBeInTheDocument()
    expect(notices.getByText(/role switching/)).toBeInTheDocument()
  })

  it("keeps an earlier answer after a failed re-run and says so", () => {
    setTriage({
      ...TRIAGE,
      status: "failed",
      answer_stale: true,
      error: "No final answer",
      agent_session_id: "session-2",
      answer_session_id: "session-1",
      uncited_citable_calls: 3,
    })
    renderPanel()

    const result = within(region("Triage result"))
    expect(result.getByRole("alert")).toHaveTextContent(
      "The latest run failed, so this is the answer of an earlier run. No final answer"
    )
    expect(
      result.getByRole("heading", { name: "True positive" })
    ).toBeInTheDocument()
    expect(region("Calls of the failed run")).not.toHaveTextContent(
      "could have been cited"
    )
  })

  it("counts the calls that could have been cited and were not", () => {
    setTriage({
      ...TRIAGE,
      agent_session_id: "session-1",
      answer_session_id: "session-1",
      uncited_citable_calls: 1,
    })
    renderPanel()

    expect(region("Other calls")).toHaveTextContent(
      "1 call, 1 could have been cited"
    )
  })

  it("indents a subagent's calls under the call that started it", () => {
    const nested = call({ subagent_type: "intel", parent_ref: "c3" })
    const nestedOther = call({
      id: "call-2",
      seq: 2,
      ref: "c2",
      display_name: "Look up IP",
      subagent_type: "intel",
      parent_ref: "c3",
      cited: false,
      status: "failed",
      error: "Not found",
      result_preview: "Not found",
    })
    const agent = call({
      id: "call-3",
      seq: 3,
      ref: "c3",
      tool_name: "Agent",
      tool_kind: "builtin",
      display_name: "Agent",
      integration: null,
      cited: false,
    })
    setTriage({
      ...TRIAGE,
      hypotheses: [
        {
          ...TRIAGE.hypotheses[0],
          tool_calls: [
            { ...TRIAGE.hypotheses[0].tool_calls[0], tool_call: nested },
          ],
        },
      ],
      tool_calls: [nested, nestedOther, agent],
    })
    renderPanel()

    const cited = within(region("C2 beacon"))
    expect(cited.getByText("Not cited here")).toBeInTheDocument()
    const citedBranch = cited.getByRole("list", {
      name: "Calls made by Agent c3",
    })
    expect(citedBranch).toHaveTextContent("Look up domain")
    expect(citedBranch).toHaveTextContent("by intel subagent")

    fireEvent.click(screen.getByRole("button", { name: /^Other calls/ }))
    const otherBranch = within(region("Other calls")).getByRole("list", {
      name: "Calls made by Agent c3",
    })
    expect(otherBranch).toHaveTextContent("Look up IP")
    expect(otherBranch).toHaveTextContent("Failed: Not found")
    expect(otherBranch).not.toHaveTextContent("Look up domain")
  })

  it("shows the saved verdict, the agent's pick, needs review and the cut-offs used", () => {
    setTriage({
      ...TRIAGE,
      triage_class: "malicious",
      triage_verdict: "suspicious",
      confidence_bps: 6500,
      p_malicious_bps: 6500,
      needs_review: true,
      verdict_mapping: {
        malicious_min_confidence_bps: 9000,
        benign_min_confidence_bps: 8550,
        needs_review_verdicts: ["suspicious", "unknown"],
      },
    })
    renderPanel("suspicious")

    const result = within(region("Triage result"))
    expect(
      result.getByRole("heading", { name: "Suspicious" })
    ).toBeInTheDocument()
    expect(result.getByText("Needs review")).toBeInTheDocument()
    expect(result.getByText(/Agent pick/)).toHaveTextContent(
      "Agent pick: Malicious, 65% confident"
    )
    expect(result.getByText(/Cut-offs for this run/)).toHaveTextContent(
      "Cut-offs for this run: malicious 90%, benign 85.5%. Verdicts that need review: Suspicious, Unknown."
    )
  })

  it("says who reviewed the case and when once a person has decided", () => {
    setTriage({
      ...TRIAGE,
      triage_verdict: "suspicious",
      needs_review: true,
      human_decided_by: "user-1",
      human_decided_at: "2026-01-02T10:00:00Z",
    })
    renderPanel("true_positive")

    const result = within(region("Triage result"))
    expect(result.queryByText("Needs review")).not.toBeInTheDocument()
    expect(
      result.getByTitle(/^Reviewed by Test Analyst on Jan 2, 2026/)
    ).toBeInTheDocument()
  })

  it("does not say reviewed for a run that never asked for review", () => {
    setTriage({
      ...TRIAGE,
      needs_review: false,
      human_decided_by: "user-1",
      human_decided_at: "2026-01-02T10:00:00Z",
    })
    renderPanel()

    expect(
      within(region("Triage result")).queryByText(/Reviewed/)
    ).not.toBeInTheDocument()
  })

  it("takes needs review from the API, never from the verdict", () => {
    setTriage({
      ...TRIAGE,
      triage_class: "benign",
      triage_verdict: "unknown",
      needs_review: false,
    })
    renderPanel("unknown")

    expect(
      within(region("Triage result")).queryByText("Needs review")
    ).not.toBeInTheDocument()
  })

  it("warns when something else closed the case during the run", () => {
    setTriage({ ...TRIAGE, closed_outside_auto_close: true })
    renderPanel()

    expect(
      screen.getByRole("list", { name: "Verdict notices" })
    ).toHaveTextContent(
      /closed during this run, but not by an auto-close rule or directly by a person/
    )
  })

  it("says which case fields triage set and why it left the others", () => {
    setTriage({
      ...TRIAGE,
      case_writes: [
        { field: "severity", value: "high", skipped_person_edit: false },
        {
          field: "priority",
          value: "low",
          skipped_person_edit: true,
          skipped_reason: "person_edit",
        },
        {
          field: "description",
          value: "A new description",
          skipped_person_edit: false,
          skipped_reason: "already_set",
        },
      ],
    })
    renderPanel()

    const [severity, priority, description] = within(
      region("Case fields set by triage")
    ).getAllByRole("listitem")
    expect(severity).toHaveTextContent("Severity")
    expect(severity).toHaveTextContent("Set by triage: High")
    expect(priority).toHaveTextContent(
      "Kept as is, because a person had edited it. Triage suggested Low"
    )
    expect(description).toHaveTextContent(
      "Kept as is, because it already had a value"
    )
    expect(description).toHaveTextContent("Suggested description")
  })

  it("names the case a refused case update was aimed at", () => {
    const update = call({
      tool_name: "core.cases.update_case",
      display_name: "Update case",
      integration: "Cases",
      status: "failed",
      error: "Triage cannot close a case.",
      result_preview: "Triage cannot close a case.",
      cited: false,
      citable: false,
    })
    const target = "11111111-1111-4111-8111-111111111111"
    mockToolCall.mockReturnValue({
      toolCall: {
        ...update,
        arguments: { case_id: target, status: "closed", priority: null },
        result: null,
      },
      toolCallIsLoading: false,
      toolCallError: null,
    } as unknown as ReturnType<typeof useCaseTriageToolCall>)
    mockTargetCase.mockReturnValue({
      targetCase: { short_id: "CASE-0007", summary: "VPN login" },
    } as ReturnType<typeof useTriageTargetCase>)
    setTriage({ ...TRIAGE, hypotheses: [], tool_calls: [update] })
    renderPanel()
    fireEvent.click(screen.getByRole("button", { name: /^Other calls/ }))

    const other = within(region("Other calls"))
    expect(
      other.getByRole("link", { name: "CASE-0007 VPN login" })
    ).toHaveAttribute("href", `/workspaces/workspace-1/cases/${target}`)
    expect(other.getByText("closed")).toBeInTheDocument()
    expect(
      other.getByText("Failed: Triage cannot close a case.")
    ).toBeInTheDocument()
    expect(other.queryByText("Priority")).not.toBeInTheDocument()
  })

  it("links a hypothesis to the knowledge entry it came from", () => {
    setTriage({
      ...TRIAGE,
      hypotheses: [
        {
          ...TRIAGE.hypotheses[0],
          knowledge_entry_id: "entry-1",
          knowledge_entry_title: "DNS beaconing",
        },
      ],
    })
    renderPanel()

    expect(
      within(region("C2 beacon")).getByRole("link", {
        name: "Knowledge: DNS beaconing",
      })
    ).toHaveAttribute(
      "href",
      "/workspaces/workspace-1/cases/knowledge?entry=entry-1"
    )
  })
})
