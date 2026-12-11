import {
  invalidateCaseActivityQueries,
  invalidateCaseListAndDetails,
} from "@/lib/cases/invalidation"
import { QueryClient } from "@/lib/query"

describe("invalidateCaseListAndDetails", () => {
  it("refetches the case list, open cases and their events", async () => {
    const queryClient = new QueryClient()
    const invalidate = jest
      .spyOn(queryClient, "invalidateQueries")
      .mockResolvedValue(undefined)

    await invalidateCaseListAndDetails(queryClient)

    const keys = invalidate.mock.calls.map(([filters]) => filters?.queryKey)
    // An open case's durations are keyed by its fetch time, so refetching
    // ["case", id] is what refreshes them after a bulk update.
    expect(keys).toEqual(
      expect.arrayContaining([["cases"], ["case"], ["case-events"]])
    )
  })
})

describe("invalidateCaseActivityQueries", () => {
  it("refetches events only after the case, which records the view", async () => {
    const queryClient = new QueryClient()
    const order: string[] = []
    let finishCaseRefetch: () => void = () => {}
    jest
      .spyOn(queryClient, "invalidateQueries")
      .mockImplementation(async (filters) => {
        const key = String(filters?.queryKey?.[0])
        order.push(`start:${key}`)
        if (key === "case") {
          await new Promise<void>((resolve) => {
            finishCaseRefetch = resolve
          })
        }
        order.push(`end:${key}`)
      })

    const done = invalidateCaseActivityQueries(queryClient, "case-1", "ws-1")
    await Promise.resolve()
    expect(order).toEqual(["start:case"])

    finishCaseRefetch()
    await done
    expect(order).toEqual([
      "start:case",
      "end:case",
      "start:case-events",
      "end:case-events",
    ])
  })
})
