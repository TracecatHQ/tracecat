import { type RefObject, useLayoutEffect, useRef, useState } from "react"

function remainingHeight(element: HTMLElement): number | undefined {
  const top = element.getBoundingClientRect().top
  let best: number | undefined
  let node = element.parentElement
  while (node) {
    const style = getComputedStyle(node)
    if (style.overflowY === "auto" || style.overflowY === "scroll") {
      const rect = node.getBoundingClientRect()
      const remaining = Math.floor(
        rect.top +
          node.clientHeight -
          Number.parseFloat(style.paddingBottom) -
          top +
          node.scrollTop
      )
      if (best === undefined || remaining > best) {
        best = remaining
      }
    }
    node = node.parentElement
  }
  return best
}

/**
 * Measures the height left between an element's top edge and the bottom of
 * its scroll container, so an empty state can center itself in the rest of
 * the page whatever it is nested in (a table cell, a card, a flex column).
 */
export function useFillRemainingHeight<T extends HTMLElement>(): {
  ref: RefObject<T>
  minHeight: number | undefined
} {
  const ref = useRef<T>(null)
  const [minHeight, setMinHeight] = useState<number>()

  // Runs after every render: bands above the element can appear or resize.
  useLayoutEffect(() => {
    const element = ref.current
    if (!element) {
      return
    }
    const measure = () => {
      const next = remainingHeight(element)
      setMinHeight(next !== undefined && next > 0 ? next : undefined)
    }
    measure()
    if (typeof ResizeObserver === "undefined") {
      return
    }
    const observer = new ResizeObserver(measure)
    observer.observe(document.body)
    return () => observer.disconnect()
  })

  return { ref, minHeight }
}
