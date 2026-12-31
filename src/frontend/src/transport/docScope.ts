// Doc scope routing for REST mode.
//
// paradoc-serve stores bundles per scope: `shared` (the legacy
// unscoped `/api/docs/{id}/...` routes), `user:me` (the signed-in
// user's personal scope) and `project:<slug>`. Non-shared docs are
// only reachable through `/api/scopes/{scope}/docs/{id}/...`.
//
// The SPA identifies the open doc by id everywhere (transport calls,
// IndexedDB keys, component props), so instead of threading a scope
// argument through every call site we keep a small id → scope registry
// here. App.tsx records the scope when a doc is selected / resolved
// from the URL, and every REST URL for a doc is built through
// `docApiPath`, which consults the registry.

export const SHARED_SCOPE = 'shared'
export const PERSONAL_SCOPE = 'user:me'

/** Normalise a scope value: empty / missing / `shared` → undefined. */
export function normalizeScope(scope?: string | null): string | undefined {
  const s = (scope || '').trim()
  if (!s || s === SHARED_SCOPE) return undefined
  return s
}

const _docScopes = new Map<string, string>()

/** Record which scope a doc id lives in. Shared (or empty) clears it. */
export function setDocScope(docId: string, scope?: string | null): void {
  if (!docId) return
  const s = normalizeScope(scope)
  if (s) _docScopes.set(docId, s)
  else _docScopes.delete(docId)
}

/** Scope registered for a doc id, or undefined for shared. */
export function getDocScope(docId: string): string | undefined {
  return _docScopes.get(docId)
}

/** Test helper: forget every registered scope and version. */
export function clearDocScopes(): void {
  _docScopes.clear()
  _docVersions.clear()
}

// The version of each doc the reader has open, or had: a newer one can go live at any time, and the page
// must not mix the two. The answer with the manifest names it (VERSION_HEADER), and `docApiPath` puts it
// into every address, for which the server then answers from that version, or 410 when it is gone.

export const VERSION_HEADER = 'X-Paradoc-Version'

const _docVersions = new Map<string, string>()

const versionKey = (docId: string, scope: string | undefined) => `${scope || SHARED_SCOPE}|${docId}`

/** The version a header names; undefined for none, or for anything that is not a version id. */
export function readVersion(header: string | null): string | undefined {
  return header && /^[0-9a-f]{32}$/.test(header) ? header : undefined
}

/** Record which version of a doc, in its registered scope, is open. None clears it. */
export function setDocVersion(docId: string, version?: string): void {
  const key = versionKey(docId, getDocScope(docId))
  if (version) _docVersions.set(key, version)
  else _docVersions.delete(key)
}

/** The version of a doc that is open, or undefined when the server named none. */
export function getDocVersion(docId: string): string | undefined {
  return _docVersions.get(versionKey(docId, getDocScope(docId)))
}

/** The version an address names. */
export function versionOf(url: string): string | undefined {
  return new URLSearchParams(url.split('#')[0].split('?')[1]).get('version') || undefined
}

function addQuery(url: string, query: string): string {
  if (!query) return url
  const [address, ...hash] = url.split('#')
  return [address + (address.includes('?') ? '&' : '?') + query, ...hash].join('#')
}

/**
 * API path for a doc resource. `suffix` is appended verbatim (it should
 * start with `/` and already be encoded), e.g. `/manifest` or
 * `/3d/<key>/blob`. Uses the scope registered for `docId` unless an
 * explicit `scope` is passed. The path names the version that is open,
 * or `version` when that is passed; `null` asks for the live one.
 */
export function docApiPath(docId: string, suffix = '', scope?: string | null, version?: string | null): string {
  const s = scope === undefined ? getDocScope(docId) : normalizeScope(scope)
  const v = version === undefined ? _docVersions.get(versionKey(docId, s)) : version
  const id = encodeURIComponent(docId)
  const path = s ? `/api/scopes/${encodeURIComponent(s)}/docs/${id}${suffix}` : `/api/docs/${id}${suffix}`
  return addQuery(path, v ? `version=${v}` : '')
}

/** The address of a file beside the one at `url`, with the same query, and so of the same version. */
export function besideUrl(url: string, name: string): string {
  const [path, query] = url.split('?')
  return addQuery(path.replace(/[^/]+$/, '') + name, query || '')
}

/**
 * An address that a doc's own text has. One of the API that belongs to the same doc gets the version that
 * is open; any other stays as it is.
 */
export function atOpenVersion(docId: string | undefined, url: string, apiBase = ''): string {
  const version = docId && getDocVersion(docId)
  const base = apiBase.replace(/\/$/, '')
  if (!version || !url.startsWith(`${base}/api/`) || versionOf(url)) return url
  const m = /^\/api\/(?:scopes\/([^/?#]+)\/)?docs\/([^/?#]+)\//.exec(url.slice(base.length))
  try {
    const own = m && decodeURIComponent(m[2]) === docId && normalizeScope(decodeURIComponent(m[1] || '')) === getDocScope(docId)
    return own ? addQuery(url, `version=${version}`) : url
  } catch {
    return url // not percent-encoded properly
  }
}

/** True for a path produced by `docApiPath` (scoped or not). */
export function isDocApiPath(url: string): boolean {
  return url.includes('/api/docs/') || url.includes('/api/scopes/')
}

export interface DocSelection {
  docId: string
  scope?: string
}

/**
 * Read `?doc=<id>&scope=<scope>` (or the `#doc=...&scope=...` hash
 * form) from a location. Returns undefined when no doc is selected.
 */
export function readDocSelection(loc: { search: string; hash: string }): DocSelection | undefined {
  const params = new URLSearchParams(loc.search)
  let docId = params.get('doc') || ''
  let scope = params.get('scope') || undefined
  if (!docId) {
    const hashParams = new URLSearchParams(loc.hash.replace(/^#/, ''))
    docId = hashParams.get('doc') || ''
    scope = hashParams.get('scope') || undefined
  }
  if (!docId) return undefined
  return { docId, scope: normalizeScope(scope) }
}

/**
 * Write a doc selection into `url` (mutated and returned). Shared docs
 * omit `scope` so their links stay identical to the pre-scope format;
 * an empty `docId` clears both params (back to the landing page).
 */
export function writeDocSelection(url: URL, docId: string, scope?: string | null): URL {
  const s = normalizeScope(scope)
  if (docId) url.searchParams.set('doc', docId)
  else url.searchParams.delete('doc')
  if (docId && s) url.searchParams.set('scope', s)
  else url.searchParams.delete('scope')
  return url
}

/**
 * URL-form scope for a `/api/landing` entry. Prefers the server's
 * `scope_ref`; otherwise derives it from the coarse `scope` label
 * (`personal` → `user:me`, `project` → `project:<slug>` when the slug
 * of the enclosing project group is known).
 */
export function landingScopeRef(
  doc: { scope?: string; scope_ref?: string },
  projectSlug?: string,
): string | undefined {
  if (doc.scope_ref) return normalizeScope(doc.scope_ref)
  if (doc.scope === 'personal') return PERSONAL_SCOPE
  if (doc.scope === 'project' && projectSlug) return `project:${projectSlug}`
  return undefined
}

/**
 * Whether a signed-in user may delete a doc in `scopeRef` -- only decides if the UI offers it; the
 * server enforces the same rule: the owner deletes personal docs, project members project docs, and
 * only admins shared ones.
 */
export function canDeleteInScope(scopeRef: string | undefined, isAdmin: boolean): boolean {
  const scope = normalizeScope(scopeRef) // undefined = shared
  if (!scope) return isAdmin
  return scope === PERSONAL_SCOPE || scope.startsWith('project:')
}
