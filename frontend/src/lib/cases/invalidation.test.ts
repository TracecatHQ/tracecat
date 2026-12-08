import { invalidateCaseListAndDetails } from "@/lib/cases/invalidation"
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
