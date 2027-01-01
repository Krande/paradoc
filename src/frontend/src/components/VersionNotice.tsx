import React from 'react'
import { VERSION_GONE, useVersionGone } from '../transport/docFetch'

/**
 * One line above the text once the version that is open is gone from the server. What has loaded stays
 * readable; only the button loads the document again, as whatever is live then.
 */
export function VersionNotice({ docId, onLoad }: { docId: string; onLoad: () => Promise<void> }) {
  const gone = useVersionGone(docId)
  const [state, setState] = React.useState<'idle' | 'loading' | 'failed'>('idle')
  if (!gone) return null

  const load = () => {
    setState('loading')
    onLoad().then(
      () => setState('idle'),
      (err) => {
        console.warn('[paradoc] loading the document again failed', err)
        setState('failed')
      },
    )
  }

  return (
    <div
      role="alert"
      data-testid="version-gone"
      className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 text-sm bg-amber-50 dark:bg-amber-950 text-amber-900 dark:text-amber-100 border-b border-amber-200 dark:border-amber-900"
    >
      <span>
        {VERSION_GONE}
        {state === 'failed' && ' The document could not be loaded again.'}
      </span>
      <button type="button" onClick={load} disabled={state === 'loading'} className="cursor-pointer font-medium underline disabled:opacity-60">
        {state === 'loading' ? 'Loading…' : 'Load the current version'}
      </button>
    </div>
  )
}
