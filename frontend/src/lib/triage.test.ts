import type {
  EvidenceRead,
  FactRead,
  HypothesisRead,
  IntentRead,
  TriageQueryRead,
} from "@/client"
import {
  bpsToPercent,
  evidenceScoreEffect,
  type FactReading,
  factReadings,
  formatBps,
  investigationSteps,
  isTriageActive,
  isTriageRerun,
  orderHypothesisTree,
  percentToBps,
} from "@/lib/triage"

function reading(
  hypothesis: Partial<HypothesisRead>,
  evidence: Partial<EvidenceRead>,
  fact: Partial<FactRead> = {}
): FactReading {
  return {
    hypothesis: {
      id: "hyp-1",
      title: "Malware",
      kind: "malicious",
      ...hypothesis,
    } as HypothesisRead,
    evidence: {
      id: "ev-1",
      fact_id: "fact-1",
      stance: "supports",
      counted: false,
      counted_direction: null,
      fact: { id: "fact-1", cited: true, ...fact },
      ...evidence,
    } as EvidenceRead,
  }
}

describe("formatBps", () => {
  it("formats basis points as a percentage", () => {
    expect(formatBps(9480)).toBe("94.8%")
    expect(formatBps(10000)).toBe("100%")
    expect(formatBps(0)).toBe("0%")
    expect(formatBps(1234, 0)).toBe("12%")
  })

  it("shows a dash for a missing value", () => {
    expect(formatBps(null)).toBe("-")
    expect(formatBps(undefined)).toBe("-")
  })
})

describe("percent conversion", () => {
  it("round-trips percent text and basis points", () => {
    expect(percentToBps("12.5")).toBe(1250)
    expect(percentToBps(" 5% ")).toBe(500)
    expect(bpsToPercent(1250)).toBe(12.5)
  })

  it("rejects text outside 0 to 100", () => {
    expect(percentToBps("")).toBeNull()
    expect(percentToBps("abc")).toBeNull()
    expect(percentToBps("101")).toBeNull()
    expect(percentToBps("-1")).toBeNull()
  })
})

describe("isTriageActive", () => {
  it("is true only while a run is queued or working", () => {
    expect(isTriageActive("pending")).toBe(true)
    expect(isTriageActive("running")).toBe(true)
    expect(isTriageActive("completed")).toBe(false)
    expect(isTriageActive("failed")).toBe(false)
    expect(isTriageActive(null)).toBe(false)
  })
})

describe("evidenceScoreEffect", () => {
  it("names the side a counted evidence moved", () => {
    const counted = reading({}, { counted: true, counted_direction: "benign" })
    expect(evidenceScoreEffect(counted, [counted])).toEqual({
      counted: true,
      label: "Counted toward benign",
    })
  })

  it("says refuting and neutral evidence do not affect the score", () => {
    for (const stance of ["refutes", "neutral"] as const) {
      const informs = reading({}, { stance })
      expect(evidenceScoreEffect(informs, [informs]).label).toBe(
        "Does not affect case score"
      )
    }
  })

  it("explains evidence that is gone", () => {
    const uncited = reading({}, {}, { cited: false })
    expect(evidenceScoreEffect(uncited, [uncited]).label).toMatch(/gone/)
  })

  it("names the hypothesis a shared fact was counted under", () => {
    const counted = reading({}, { counted: true })
    const repeat = reading(
      { id: "hyp-2", title: "Lateral movement" },
      { id: "ev-2" }
    )
    expect(evidenceScoreEffect(repeat, [counted, repeat]).label).toBe(
      "Not counted: counted under Malware"
    )
  })

  it("explains a fact that supports both sides", () => {
    const malicious = reading({}, {})
    const benign = reading({ id: "hyp-2", kind: "benign" }, { id: "ev-2" })
    expect(evidenceScoreEffect(malicious, [malicious, benign]).label).toMatch(
      /other side/
    )
  })

  it("falls back to the per-tactic limit", () => {
    const weaker = reading({}, {})
    expect(evidenceScoreEffect(weaker, [weaker]).label).toMatch(/stronger/)
  })
})

describe("factReadings", () => {
  it("groups evidence from every hypothesis by fact", () => {
    const first = reading({}, {})
    const second = reading({ id: "hyp-2" }, { id: "ev-2" })
    const readings = factReadings([
      { ...first.hypothesis, evidence: [first.evidence] },
      { ...second.hypothesis, evidence: [second.evidence] },
    ])
    expect(readings.get("fact-1")?.map((item) => item.hypothesis.id)).toEqual([
      "hyp-1",
      "hyp-2",
    ])
  })
})

describe("investigationSteps", () => {
  it("orders intents and intent-less queries by time and attaches facts", () => {
    const intent = {
      id: "intent-1",
      hypothesis_id: "hyp-1",
      question: "Was it run?",
      created_at: "2026-01-01T00:02:00Z",
    } as IntentRead
    const ran = {
      id: "query-1",
      intent_id: "intent-1",
      created_at: "2026-01-01T00:03:00Z",
    } as TriageQueryRead
    const bare = {
      id: "query-2",
      intent_id: null,
      created_at: "2026-01-01T00:01:00Z",
    } as TriageQueryRead
    const facts = [
      { id: "fact-1", intent_id: "intent-1", query_id: "query-1" },
      { id: "fact-2", intent_id: null, query_id: "query-2" },
      { id: "fact-3", intent_id: "intent-1", query_id: null },
      { id: "fact-4", intent_id: null, query_id: null },
    ] as FactRead[]
    const steps = investigationSteps({
      intents: [intent],
      queries: [ran, bare],
      caseQueries: [ran, bare],
      caseFacts: facts,
    })
    expect(steps.map((step) => step.key)).toEqual([
      "query-query-2",
      "intent-intent-1",
    ])
    expect(steps[0].facts.map((fact) => fact.id)).toEqual(["fact-2"])
    expect(steps[1].queries).toEqual([ran])
    expect(steps[1].facts.map((fact) => fact.id)).toEqual(["fact-1", "fact-3"])
  })
})

describe("orderHypothesisTree", () => {
  it("puts each child after its parent", () => {
    const ordered = orderHypothesisTree([
      { id: "child", parent_id: "root" },
      { id: "root", parent_id: null },
      { id: "other", parent_id: null },
      { id: "orphan", parent_id: "missing" },
    ])
    expect(ordered.map((hypothesis) => hypothesis.id)).toEqual([
      "root",
      "child",
      "other",
      "orphan",
    ])
  })
})

describe("isTriageRerun", () => {
  it("is false for a first run and true for a later one", () => {
    expect(isTriageRerun("pending", 0)).toBe(false)
    expect(isTriageRerun("running", 1)).toBe(false)
    expect(isTriageRerun("pending", 1)).toBe(true)
    expect(isTriageRerun("running", 2)).toBe(true)
    expect(isTriageRerun("completed", 2)).toBe(false)
  })
})
