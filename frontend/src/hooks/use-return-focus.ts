import { useRef } from "react"

/**
 * Focus handlers for a dialog opened from state rather than a trigger. Radix
 * returns focus to a dialog's trigger; without one focus falls to the page
 * body. Spread the result on the dialog content to send focus back to the
 * control that was focused when the dialog opened.
 */
export function useReturnFocus(): {
  onOpenAutoFocus: () => void
  onCloseAutoFocus: (event: Event) => void
} {
  const openerRef = useRef<HTMLElement | null>(null)
  return {
    onOpenAutoFocus() {
      openerRef.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null
    },
    onCloseAutoFocus(event) {
      if (openerRef.current?.isConnected) {
        event.preventDefault()
        openerRef.current.focus()
      }
    },
  }
}
