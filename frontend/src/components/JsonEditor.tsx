import { useState } from 'react'

import { Button, FormError, Textarea } from './ui'

/**
 * A JSON body editor for the API's richer payloads (routing policies, experiments, runs).
 * Parses locally; the server validates and its error (with the offending field) is shown.
 */
export function JsonEditor({
  initial,
  onSubmit,
  submitLabel = 'Save',
  busy,
  error,
  rows = 16,
}: {
  initial: unknown
  onSubmit: (value: unknown) => void
  submitLabel?: string
  busy?: boolean
  error?: unknown
  rows?: number
}) {
  const [text, setText] = useState(() => JSON.stringify(initial, null, 2))
  const [parseError, setParseError] = useState<string | null>(null)
  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault()
        try {
          const value: unknown = JSON.parse(text)
          setParseError(null)
          onSubmit(value)
        } catch (err) {
          setParseError(`Invalid JSON: ${(err as Error).message}`)
        }
      }}
    >
      <Textarea
        aria-label="JSON body"
        rows={rows}
        spellCheck={false}
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      {parseError && (
        <p role="alert" className="text-sm text-critical-ink">
          {parseError}
        </p>
      )}
      <FormError error={error} />
      <div className="flex justify-end">
        <Button type="submit" variant="primary" disabled={busy}>
          {busy ? 'Saving…' : submitLabel}
        </Button>
      </div>
    </form>
  )
}
