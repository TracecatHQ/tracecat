"use client"

import { useId, useRef, useState } from "react"
import { Input, type InputProps } from "@/components/ui/input"

/** A settings input that commits valid changes on Enter or blur. */
export type AutoSaveInputProps = Omit<
  InputProps,
  "value" | "defaultValue" | "onChange" | "onBlur" | "onKeyDown"
> & {
  value: string
  /** Reject on failure; return the canonical value if the server transformed it. */
  onSave: (value: string) => Promise<string | void>
  /** Return a short inline error when the value is invalid. */
  validate?: (value: string) => string | undefined
  /** Normalize the draft before comparing, validating, and saving it. */
  normalize?: (value: string) => string
}

/** Edits a saved setting without a form submit button. Escape discards edits. */
export function AutoSaveInput({
  value,
  onSave,
  validate,
  normalize,
  readOnly,
  ...inputProps
}: AutoSaveInputProps) {
  const errorId = useId()
  const [draft, setDraft] = useState<string>()
  const [committed, setCommitted] = useState<{ from: string; to: string }>()
  const [error, setError] = useState<string>()
  const [pending, setPending] = useState(false)
  const saving = useRef(false)
  if (committed && committed.from !== value) {
    setCommitted(undefined)
  }
  const saved = committed?.from === value ? committed.to : value

  async function commit(input: HTMLInputElement) {
    if (
      draft === undefined ||
      saving.current ||
      readOnly ||
      inputProps.disabled
    ) {
      return
    }
    const next = normalize?.(draft) ?? draft
    if (next === (normalize?.(saved) ?? saved)) {
      setDraft(undefined)
      return
    }
    const validationError =
      validate?.(next) ||
      (input.validity.valid ? undefined : input.validationMessage)
    if (validationError) {
      setError(validationError)
      setDraft(undefined)
      return
    }
    saving.current = true
    setPending(true)
    try {
      const canonical = await onSave(next)
      setCommitted({ from: value, to: canonical ?? next })
    } catch {
      setError("Could not save this change.")
    } finally {
      setDraft(undefined)
      setPending(false)
      saving.current = false
    }
  }

  return (
    <div className="flex w-full min-w-0 flex-col gap-1">
      <Input
        {...inputProps}
        data-auto-save-draft={draft !== undefined && !pending ? "" : undefined}
        value={draft ?? saved}
        readOnly={readOnly || pending}
        aria-invalid={Boolean(error) || inputProps["aria-invalid"]}
        aria-describedby={
          [inputProps["aria-describedby"], error && errorId]
            .filter(Boolean)
            .join(" ") || undefined
        }
        onChange={(event) => {
          setDraft(event.currentTarget.value)
          setError(undefined)
        }}
        onBlur={(event) => void commit(event.currentTarget)}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) {
            return
          }
          if (event.key === "Enter") {
            event.preventDefault()
            void commit(event.currentTarget)
          } else if (event.key === "Escape" && !saving.current) {
            setDraft(undefined)
            setError(undefined)
          }
        }}
      />
      {error && (
        <p id={errorId} role="alert" className="text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  )
}
