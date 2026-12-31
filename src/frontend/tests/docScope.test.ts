// Unit tests for the doc-scope URL helpers. Run with `npm test`
// (Node's built-in test runner; Node >= 22.6 strips the TS types).
import assert from 'node:assert/strict'
import { beforeEach, describe, it } from 'node:test'

import {
  atOpenVersion,
  besideUrl,
  canDeleteInScope,
  clearDocScopes,
  docApiPath,
  getDocScope,
  getDocVersion,
  isDocApiPath,
  landingScopeRef,
  normalizeScope,
  readDocSelection,
  readVersion,
  setDocScope,
  setDocVersion,
  versionOf,
  writeDocSelection,
} from '../src/transport/docScope.ts'

beforeEach(() => clearDocScopes())

describe('normalizeScope', () => {
  it('maps empty and shared to undefined', () => {
    assert.equal(normalizeScope(undefined), undefined)
    assert.equal(normalizeScope(null), undefined)
    assert.equal(normalizeScope(''), undefined)
    assert.equal(normalizeScope('shared'), undefined)
    assert.equal(normalizeScope('user:me'), 'user:me')
    assert.equal(normalizeScope('project:demo'), 'project:demo')
  })
})

describe('docApiPath', () => {
  it('uses the legacy unscoped route for shared docs', () => {
    assert.equal(docApiPath('demo-doc', '/manifest'), '/api/docs/demo-doc/manifest')
    setDocScope('demo-doc', 'shared')
    assert.equal(docApiPath('demo-doc', '/manifest'), '/api/docs/demo-doc/manifest')
  })

  it('routes registered personal / project docs through /api/scopes', () => {
    setDocScope('demo-doc', 'user:me')
    assert.equal(
      docApiPath('demo-doc', '/sections/0'),
      '/api/scopes/user%3Ame/docs/demo-doc/sections/0',
    )
    setDocScope('other-doc', 'project:demo-project')
    assert.equal(
      docApiPath('other-doc', '/3d/fig/blob'),
      '/api/scopes/project%3Ademo-project/docs/other-doc/3d/fig/blob',
    )
    // Unregistered ids stay shared.
    assert.equal(docApiPath('third-doc', '/plots'), '/api/docs/third-doc/plots')
  })

  it('honours an explicit scope argument over the registry', () => {
    setDocScope('demo-doc', 'user:me')
    assert.equal(docApiPath('demo-doc', '/manifest', 'shared'), '/api/docs/demo-doc/manifest')
    assert.equal(
      docApiPath('plain-doc', '/manifest', 'user:me'),
      '/api/scopes/user%3Ame/docs/plain-doc/manifest',
    )
  })

  it('encodes the doc id', () => {
    assert.equal(docApiPath('a b/c'), '/api/docs/a%20b%2Fc')
  })

  it('setDocScope(shared) clears a registration', () => {
    setDocScope('demo-doc', 'user:me')
    setDocScope('demo-doc', undefined)
    assert.equal(getDocScope('demo-doc'), undefined)
  })

  it('isDocApiPath recognises both route families', () => {
    assert.ok(isDocApiPath('/api/docs/demo-doc/files/x.png'))
    assert.ok(isDocApiPath('https://reports.example.com/api/scopes/user%3Ame/docs/d/files/x.png'))
    assert.ok(!isDocApiPath('files/x.png'))
  })
})

describe('URL selection round-trip', () => {
  const roundTrip = (docId: string, scope?: string) => {
    const url = writeDocSelection(new URL('https://reports.example.com/?view=page'), docId, scope)
    return { url, sel: readDocSelection({ search: url.search, hash: url.hash }) }
  }

  it('omits scope for shared docs so old links stay identical', () => {
    const { url, sel } = roundTrip('demo-doc', 'shared')
    assert.equal(url.search, '?view=page&doc=demo-doc')
    assert.deepEqual(sel, { docId: 'demo-doc', scope: undefined })
  })

  it('carries personal and project scopes', () => {
    const personal = roundTrip('demo-doc', 'user:me')
    assert.equal(personal.url.searchParams.get('scope'), 'user:me')
    assert.deepEqual(personal.sel, { docId: 'demo-doc', scope: 'user:me' })

    const project = roundTrip('demo-doc', 'project:demo-project')
    assert.deepEqual(project.sel, { docId: 'demo-doc', scope: 'project:demo-project' })
  })

  it('empty doc id clears doc and scope (back to landing)', () => {
    const url = new URL('https://reports.example.com/?doc=demo-doc&scope=user:me')
    writeDocSelection(url, '')
    assert.equal(url.search, '')
    assert.equal(readDocSelection({ search: url.search, hash: url.hash }), undefined)
  })

  it('switching from a scoped doc to a shared one drops scope', () => {
    const url = new URL('https://reports.example.com/?doc=demo-doc&scope=user:me')
    writeDocSelection(url, 'shared-doc')
    assert.equal(url.searchParams.get('scope'), null)
  })

  it('reads legacy query and hash forms', () => {
    assert.deepEqual(readDocSelection({ search: '?doc=demo-doc', hash: '' }), {
      docId: 'demo-doc',
      scope: undefined,
    })
    assert.deepEqual(readDocSelection({ search: '', hash: '#doc=demo%20doc&scope=user:me' }), {
      docId: 'demo doc',
      scope: 'user:me',
    })
  })
})

describe('landingScopeRef', () => {
  it('prefers the server-provided scope_ref', () => {
    assert.equal(landingScopeRef({ scope: 'project', scope_ref: 'project:demo-project' }), 'project:demo-project')
    assert.equal(landingScopeRef({ scope: 'shared', scope_ref: 'shared' }), undefined)
  })

  it('derives from the coarse label on older servers', () => {
    assert.equal(landingScopeRef({ scope: 'personal' }), 'user:me')
    assert.equal(landingScopeRef({ scope: 'project' }, 'demo-project'), 'project:demo-project')
    assert.equal(landingScopeRef({ scope: 'shared' }), undefined)
    assert.equal(landingScopeRef({}), undefined)
  })
})

describe('canDeleteInScope', () => {
  it('offers delete on personal and project docs to any signed-in user', () => {
    assert.equal(canDeleteInScope('user:me', false), true)
    assert.equal(canDeleteInScope('project:demo', false), true)
  })
  it('offers delete on shared docs to admins only', () => {
    assert.equal(canDeleteInScope('shared', false), false)
    assert.equal(canDeleteInScope(undefined, false), false)
    assert.equal(canDeleteInScope('shared', true), true)
  })
})

describe('the open version of a doc', () => {
  const V1 = '1'.repeat(32)
  const V2 = '2'.repeat(32)

  it('is in every address of the doc, after a query that is there already', () => {
    setDocVersion('demo-doc', V1)
    assert.equal(docApiPath('demo-doc', '/sections/0'), `/api/docs/demo-doc/sections/0?version=${V1}`)
    assert.equal(docApiPath('demo-doc'), `/api/docs/demo-doc?version=${V1}`)
    assert.equal(docApiPath('demo-doc', '/3d/fig/blob?v=abc'), `/api/docs/demo-doc/3d/fig/blob?v=abc&version=${V1}`)
    // The `?` of a file's name is encoded, so it starts no query.
    assert.equal(docApiPath('demo-doc', '/files/a.png%3Fv%3D1'), `/api/docs/demo-doc/files/a.png%3Fv%3D1?version=${V1}`)
  })

  it('changes no address of a doc without one', () => {
    setDocVersion('demo-doc', V1)
    assert.equal(docApiPath('other-doc', '/3d/fig/blob?v=abc'), '/api/docs/other-doc/3d/fig/blob?v=abc')
    setDocVersion('demo-doc', undefined)
    assert.equal(getDocVersion('demo-doc'), undefined)
    assert.equal(docApiPath('demo-doc', '/sections/0'), '/api/docs/demo-doc/sections/0')
  })

  it('belongs to one scope', () => {
    setDocVersion('demo-doc', V1)
    setDocScope('demo-doc', 'user:me')
    assert.equal(docApiPath('demo-doc', '/tables'), '/api/scopes/user%3Ame/docs/demo-doc/tables')
    setDocVersion('demo-doc', V2)
    assert.equal(docApiPath('demo-doc', '/tables'), `/api/scopes/user%3Ame/docs/demo-doc/tables?version=${V2}`)
    assert.equal(docApiPath('demo-doc', '/tables', 'shared'), `/api/docs/demo-doc/tables?version=${V1}`)
  })

  it('gives way to an explicit one, and to none for the live version', () => {
    setDocVersion('demo-doc', V1)
    assert.equal(docApiPath('demo-doc', '/tables', undefined, V2), `/api/docs/demo-doc/tables?version=${V2}`)
    assert.equal(docApiPath('demo-doc', '/manifest', undefined, null), '/api/docs/demo-doc/manifest')
  })

  it('is read from the header only in the form of a version id', () => {
    assert.equal(readVersion(V1), V1)
    for (const header of [null, '', 'v1', `${V1}, ${V1}`, V1 + '0', 'A'.repeat(32)]) assert.equal(readVersion(header), undefined)
  })

  it('can be read from an address', () => {
    assert.equal(versionOf(`/api/docs/d/files/a?v=1&version=${V1}#top`), V1)
    assert.equal(versionOf('/api/docs/d/files/a?v=1'), undefined)
    assert.equal(versionOf('/api/docs/d/files/a'), undefined)
  })

  it('stays with the files beside another one', () => {
    const manifest = `/api/docs/d/3d/k/fea/fea.manifest.json?version=${V1}`
    assert.equal(besideUrl(manifest, 'fields/u.bin'), `/api/docs/d/3d/k/fea/fields/u.bin?version=${V1}`)
    assert.equal(besideUrl(manifest, 'u.bin?v=2'), `/api/docs/d/3d/k/fea/u.bin?v=2&version=${V1}`)
    assert.equal(besideUrl('./assets/3d/k/fea.manifest.json', 'u.bin'), './assets/3d/k/u.bin')
  })

  it("goes into an API address in the doc's own text, and into no other", () => {
    setDocVersion('demo-doc', V1)
    setDocVersion('other-doc', V2)
    const at = (url: string, base?: string) => atOpenVersion('demo-doc', url, base)
    assert.equal(at('/api/docs/demo-doc/files/a.csv#row=2'), `/api/docs/demo-doc/files/a.csv?version=${V1}#row=2`)
    assert.equal(at('/api/scopes/shared/docs/demo-doc/files/a'), `/api/scopes/shared/docs/demo-doc/files/a?version=${V1}`)
    assert.equal(at('https://h.example/api/docs/demo-doc/files/a', 'https://h.example/'), `https://h.example/api/docs/demo-doc/files/a?version=${V1}`)
    for (const url of [
      `/api/docs/demo-doc/files/a?version=${V2}`,
      '/api/docs/other-doc/files/a',
      '/api/scopes/user:me/docs/demo-doc/files/a',
      '/api/docs/%zz/files/a',
      'https://h.example/api/docs/demo-doc/files/a',
      'files/a.csv',
      '#part',
      '',
    ]) assert.equal(at(url), url)
    assert.equal(atOpenVersion(undefined, '/api/docs/demo-doc/files/a'), '/api/docs/demo-doc/files/a')
  })
})
