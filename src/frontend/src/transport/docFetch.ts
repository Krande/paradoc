// Every request for a part of a document goes through `docFetch`: it notices that the version the page
// has open is no longer on the server (410), whichever part finds out first.

import { create } from 'zustand'
import { authedFetch } from '../services/auth/oidc'
import { getDocVersion, versionOf } from './docScope'

export const VERSION_GONE = 'This version of the document is no longer available.'

export class VersionGoneError extends Error {
  constructor() {
    super(VERSION_GONE)
    this.name = 'VersionGoneError'
  }
}

const useGoneVersions = create<{ gone: ReadonlySet<string> }>(() => ({ gone: new Set() }))

function setGone(version: string, isGone: boolean): void {
  const { gone } = useGoneVersions.getState()
  if (gone.has(version) === isGone) return
  const next = new Set(gone)
  if (isGone) next.add(version)
  else next.delete(version)
  useGoneVersions.setState({ gone: next })
}

/** `authedFetch`, which throws a `VersionGoneError` when the version that the address names is gone. */
export async function docFetch(url: string, init?: RequestInit): Promise<Response> {
  const res = await authedFetch(url, init)
  const version = res.status === 410 ? versionOf(url) : undefined
  if (!version) return res
  setGone(version, true)
  throw new VersionGoneError()
}

/** The server has just named this version as the live one, so what an earlier request found no longer counts. */
export function versionIsLive(version: string): void {
  setGone(version, false)
}

/** Whether a request found that the open version of a document is gone. */
export function useVersionGone(docId: string | undefined): boolean {
  const gone = useGoneVersions((s) => s.gone)
  const version = docId && getDocVersion(docId)
  return !!version && gone.has(version)
}
