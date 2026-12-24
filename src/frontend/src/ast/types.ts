// Minimal Pandoc JSON AST type declarations for core nodes we render
// See: https://pandoc.org/lua-filters.html for structure; we model a pragmatic subset.

export type PandocInline =
  | Str | Space | SoftBreak | LineBreak | Emph | Strong | Code | Link | Image | Span | Math
  | Quoted | Superscript | Subscript | Strikeout | Underline | SmallCaps | Cite | Note
export type PandocBlock = Para | Plain | Figure | Header | BulletList | OrderedList | CodeBlock | BlockQuote | HorizontalRule | RawBlock | Div | Table

// Attr can be in object form {id, classes, attributes} or array form [id, [classes], [[key, value], ...]]
export type Attr = AttrObject | AttrArray

export interface AttrObject {
  id: string
  classes: string[]
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  attributes: Record<string, any>
}

// Array form: [id, [classes], [[key, value], ...]]
// The third element is an array of [key, value] pairs, not a Record
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type AttrArray = [string, string[], Array<[string, string]>]

export interface Str { t: 'Str'; c: string }
export interface Space { t: 'Space' }
export interface SoftBreak { t: 'SoftBreak' }
export interface LineBreak { t: 'LineBreak' }
export interface Emph { t: 'Emph'; c: PandocInline[] }
export interface Strong { t: 'Strong'; c: PandocInline[] }
export interface Code { t: 'Code'; c: [Attr, string] }
export interface Link { t: 'Link'; c: [Attr, PandocInline[], [string, string]] }
export interface Image { t: 'Image'; c: [Attr, PandocInline[], [string, string]] }
export interface Span { t: 'Span'; c: [Attr, PandocInline[]] }
export interface Math { t: 'Math'; c: [{ t: string }, string] }
export interface Quoted { t: 'Quoted'; c: [{ t: 'SingleQuote' | 'DoubleQuote' }, PandocInline[]] }
export interface Superscript { t: 'Superscript'; c: PandocInline[] }
export interface Subscript { t: 'Subscript'; c: PandocInline[] }
export interface Strikeout { t: 'Strikeout'; c: PandocInline[] }
export interface Underline { t: 'Underline'; c: PandocInline[] }
export interface SmallCaps { t: 'SmallCaps'; c: PandocInline[] }
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export interface Cite { t: 'Cite'; c: [any[], PandocInline[]] }

// A footnote: its text stands where the text refers to it.
export interface Note { t: 'Note'; c: PandocBlock[] }

export interface Plain { t: 'Plain'; c: PandocInline[] }
export interface Para { t: 'Para'; c: PandocInline[] }
export interface Header { t: 'Header'; c: [number, Attr, PandocInline[]] }
export interface BulletList { t: 'BulletList'; c: (PandocBlock[])[] }
export interface OrderedList { t: 'OrderedList'; c: [[number, string, string], (PandocBlock[])[]] }
export interface CodeBlock { t: 'CodeBlock'; c: [Attr, string] }
export interface BlockQuote { t: 'BlockQuote'; c: PandocBlock[] }
export interface HorizontalRule { t: 'HorizontalRule' }
export interface RawBlock { t: 'RawBlock'; c: [string, string] }
export interface Div { t: 'Div'; c: [Attr, PandocBlock[]] }

// Pandoc v3+ Figure: c = [Attr, Caption, [Blocks content]]
// Caption is [ShortCaption|null, [Blocks]] — kept loose because we only
// peek at the first caption block's inlines in the renderer.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export interface Figure { t: 'Figure'; c: [Attr, any, PandocBlock[]] }

// Table structure in Pandoc JSON
// Table: [Attr, Caption, [ColSpec], TableHead, [TableBody], TableFoot]
export interface Table {
  t: 'Table'
  c: [
    Attr, // table attributes
    any, // caption
    any[], // column specifications
    any, // table head
    any[], // table bodies
    any // table foot
  ]
}

export interface PandocDocument {
  // top-level Pandoc JSON: { pandoc-api-version: [..], meta: {}, blocks: [...] }
  'pandoc-api-version'?: unknown
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  meta?: Record<string, any>
  blocks: PandocBlock[]
}

export interface SectionMeta {
  id: string // section id (e.g., h1 anchor)
  title: string
  index: number // ordering in the document
  level: number // header level of the section root
  isAppendix?: boolean // whether this section is in the appendix
}

export interface SectionBundle {
  section: SectionMeta
  doc: PandocDocument // blocks limited to the section
}

export interface DocManifest {
  docId: string
  sections: SectionMeta[]
  assetBase?: string // optional: base URL for resolving relative asset paths
  /**
   * Bundle freshness markers. Stamped by paradoc.io.ast.exporter at
   * static-export time (mirrors BundleManifest fields). The SPA
   * reads `published_at` on every fetchManifest, compares against
   * the cached entry, and wipes per-docId IndexedDB stores on
   * mismatch — that's the auto-invalidation hook so a bundle
   * rebuild doesn't keep serving stale AST out of IDB.
   *
   * `git` mirrors BundleManifest.git so AboutModal can show
   * branch@short_commit + dirty flag in static / embed mode where
   * there's no /api/info to query.
   */
  published_at?: string
  paradoc_version?: string
  git?: {
    commit?: string
    short_commit?: string
    branch?: string
    author_email?: string
    author_name?: string
    timestamp?: string
    remote_url?: string
    is_dirty?: boolean
  }
  // Optional additional data like cross-ref registry can be added later
}
