import DOMPurify from 'dompurify'

// What a document may put on the page. The reader draws documents other people wrote, so their raw
// HTML, attributes and addresses pass through the lists below; what is not listed is left out, and
// the text inside an element that is not listed stays.

const HTML_TAGS = [
  'a', 'abbr', 'address', 'article', 'aside', 'audio', 'b', 'bdi', 'bdo', 'big', 'blockquote', 'br', 'caption',
  'center', 'cite', 'code', 'col', 'colgroup', 'data', 'dd', 'del', 'details', 'dfn', 'div', 'dl', 'dt', 'em',
  'figcaption', 'figure', 'font', 'footer', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'i', 'img', 'ins',
  'kbd', 'li', 'main', 'mark', 'nav', 'ol', 'p', 'pre', 'q', 'rp', 'rt', 'ruby', 's', 'samp', 'section', 'small',
  'source', 'span', 'strike', 'strong', 'sub', 'summary', 'sup', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead',
  'time', 'tr', 'tt', 'u', 'ul', 'var', 'video', 'wbr',
]
const SVG_TAGS = [
  'svg', 'g', 'defs', 'symbol', 'use', 'title', 'desc', 'path', 'rect', 'circle', 'ellipse', 'line', 'polyline',
  'polygon', 'text', 'tspan', 'textPath', 'linearGradient', 'radialGradient', 'stop', 'clipPath', 'marker', 'pattern',
]
const HTML_ATTRS = [
  'id', 'class', 'title', 'style', 'lang', 'dir', 'role', 'width', 'height', 'alt', 'href', 'src', 'name', 'open',
  'align', 'valign', 'colspan', 'rowspan', 'headers', 'scope', 'span', 'border', 'cellpadding', 'cellspacing',
  'bgcolor', 'color', 'face', 'size', 'start', 'reversed', 'type', 'value', 'cite', 'datetime', 'loading',
  'controls', 'loop', 'muted', 'poster', 'preload', 'target',
]
const SVG_ATTRS = [
  'xmlns', 'viewBox', 'preserveAspectRatio', 'version', 'transform', 'd', 'x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy',
  'r', 'rx', 'ry', 'fx', 'fy', 'dx', 'dy', 'rotate', 'points', 'pathLength', 'textLength', 'lengthAdjust', 'offset',
  'gradientUnits', 'gradientTransform', 'spreadMethod', 'patternUnits', 'patternContentUnits', 'patternTransform',
  'clipPathUnits', 'markerUnits', 'markerWidth', 'markerHeight', 'refX', 'refY', 'orient', 'xlink:href',
  'fill', 'fill-opacity', 'fill-rule', 'clip-path', 'clip-rule', 'stroke', 'stroke-width', 'stroke-opacity',
  'stroke-dasharray', 'stroke-dashoffset', 'stroke-linecap', 'stroke-linejoin', 'stroke-miterlimit', 'vector-effect',
  'marker-start', 'marker-mid', 'marker-end', 'opacity', 'stop-color', 'stop-opacity', 'font-family', 'font-size',
  'font-style', 'font-weight', 'letter-spacing', 'word-spacing', 'text-anchor', 'text-decoration',
  'dominant-baseline', 'alignment-baseline', 'baseline-shift', 'visibility', 'display',
]

// Nothing here places an element outside its spot in the text, or loads a file.
const STYLE_PROPERTY = new RegExp(
  '^(' +
    [
      'color', 'background(-color)?', 'opacity', 'display', 'float', 'clear', 'visibility', 'vertical-align',
      '(min-|max-)?(width|height)', 'aspect-ratio', 'object-fit', 'box-sizing', 'overflow(-x|-y|-wrap)?',
      '(margin|padding)(-(top|right|bottom|left))?',
      'border(-(top|right|bottom|left))?(-(color|style|width))?', 'border(-(top|bottom)-(left|right))?-radius',
      'border-(collapse|spacing)', 'caption-side', 'table-layout', 'empty-cells', 'list-style(-type)?',
      'font(-(family|size|style|weight|variant|stretch))?', 'line-height', 'letter-spacing', 'word-spacing',
      'text-(align|align-last|anchor|decoration|decoration-(color|line|style)|indent|overflow|transform)',
      'white-space', 'word-(break|wrap)', 'hyphens', 'tab-size', 'direction',
      'columns', 'column-(count|gap|width)', 'row-gap', 'gap', 'flex(-(basis|direction|flow|grow|shrink|wrap))?',
      '(justify|align)-(content|items|self)', 'grid-template-columns',
      '(page-)?break-(before|after|inside)',
      'fill(-(opacity|rule))?', 'stroke(-(dasharray|dashoffset|linecap|linejoin|miterlimit|opacity|width))?',
      'stop-(color|opacity)', 'dominant-baseline',
    ].join('|') +
    ')$',
)
// No backslash (it can spell any character) and no function but these.
const STYLE_VALUE = /^[\w\s.,%#+\-*/()'"]+$/
const STYLE_FUNCTION = /([\w-]*)\s*\(/g
const STYLE_FUNCTIONS = new Set(['', 'rgb', 'rgba', 'hsl', 'hsla', 'calc', 'min', 'max', 'repeat', 'minmax'])

/** The listed declarations of a `style` attribute as [property, value] pairs. */
function styleDeclarations(style: string): Array<[string, string]> {
  const out: Array<[string, string]> = []
  for (const declaration of style.split(';')) {
    const colon = declaration.indexOf(':')
    if (colon < 0) continue
    const property = declaration.slice(0, colon).trim().toLowerCase()
    const value = declaration.slice(colon + 1).replace(/!\s*important\s*$/i, '').trim()
    if (!STYLE_PROPERTY.test(property) || !STYLE_VALUE.test(value)) continue
    if (Array.from(value.matchAll(STYLE_FUNCTION)).some((m) => !STYLE_FUNCTIONS.has(m[1].toLowerCase()))) continue
    // A negative margin moves an element over its neighbours.
    if (property.startsWith('margin') && /-|calc|min|max/i.test(value)) continue
    out.push([property, value])
  }
  return out
}

/** The listed part of a `style` attribute, as text. */
export function safeStyle(style: string): string {
  return styleDeclarations(style).map(([property, value]) => `${property}: ${value}`).join('; ')
}

/** The listed part of a `style` attribute, as React takes it. */
export function safeStyleObject(style: string): Record<string, string> | undefined {
  const entries = styleDeclarations(style).map(([p, v]) => [p.replace(/-([a-z])/g, (_, c) => c.toUpperCase()), v])
  return entries.length > 0 ? Object.fromEntries(entries) : undefined
}

const LINK_SCHEMES = new Set(['http', 'https', 'mailto'])
const FILE_SCHEMES = new Set(['http', 'https'])
const RASTER_IMAGE = /^data:image\/(png|jpe?g|gif|webp|bmp|avif|x-icon)[;,]/i

/** The scheme a browser reads in an address: it skips spaces and control characters. */
function schemeOf(url: string): string | undefined {
  // eslint-disable-next-line no-control-regex
  return /^([a-z][a-z0-9+.-]*):/i.exec(url.replace(/[\u0000-\u0020\u007f-\u00a0\u1680\u180e\u2000-\u200f\u2028-\u202f\u205f-\u2060\u3000\ufeff]/g, ''))?.[1].toLowerCase()
}

/** The address of a link: http, https, mailto, relative or `#...`. Undefined for any other. */
export function safeLinkUrl(url: string): string | undefined {
  const scheme = schemeOf(url)
  return scheme === undefined || LINK_SCHEMES.has(scheme) ? url : undefined
}

/** The address of an image: http, https, relative, or a raster image as `data:`. */
export function safeImageUrl(url: string): string | undefined {
  const scheme = schemeOf(url)
  if (scheme === undefined || FILE_SCHEMES.has(scheme)) return url
  return RASTER_IMAGE.test(url.trim()) ? url : undefined
}

/**
 * An id a document may give. The browser also offers an element under its id as a property of
 * `window`, so the names the reader and Plotly look up there are not for documents.
 */
export function safeId(id: string): string | undefined {
  return /^(__PARADOC|Plotly(Config)?$|MathJax$)/.test(id) ? undefined : id
}

/** The classes of a document without those of the reader's own stylesheet that lift an element off the page. */
export function safeClasses(classes: string[]): string[] {
  return classes.filter((c) => !/(^|:)!?(fixed|absolute|sticky)!?$/.test(c))
}

const DATA_ATTRIBUTE = /^data-[a-z0-9_.-]+$/i
const ARIA_ATTRIBUTE = /^aria-[a-z]+$/i
const PLAIN_ATTRIBUTES = new Set(['width', 'height', 'title', 'alt', 'lang', 'dir', 'role'])

/** The listed `key=value` attributes of a Pandoc element, as React props. */
export function safeProps(pairs: Array<[string, string]>): Record<string, any> {
  const props: Record<string, any> = {}
  for (const [key, value] of pairs) {
    if (key === 'style') {
      const style = safeStyleObject(value)
      if (style) props.style = style
    } else if (key === 'target') {
      if (value === '_blank') props.target = value
    } else if (PLAIN_ATTRIBUTES.has(key) || DATA_ATTRIBUTE.test(key) || ARIA_ATTRIBUTE.test(key)) {
      props[key] = value
    }
  }
  return props
}

/** Whether a drawing attribute refers to nothing but a part of its own document. */
function isLocalPaint(value: string): boolean {
  if (value.includes('\\')) return false
  return !/url\s*\(/i.test(value) || /^\s*url\(\s*['"]?#[\w:.-]+['"]?\s*\)\s*[\w#]*\s*$/i.test(value)
}

const PAINT_ATTRS = new Set(['fill', 'stroke', 'clip-path', 'marker-start', 'marker-mid', 'marker-end'])

/** The value a listed attribute of raw HTML keeps; undefined leaves the attribute out. */
function attributeValue(tag: string, name: string, value: string): string | undefined {
  switch (name) {
    case 'style': return safeStyle(value) || undefined
    case 'class': return safeClasses(value.split(/\s+/)).join(' ')
    case 'id': return safeId(value)
    case 'name': return tag === 'a' ? safeId(value) : undefined
    case 'target': return value === '_blank' ? value : undefined
    case 'src':
    case 'poster': return safeImageUrl(value)
    case 'cite': return safeLinkUrl(value)
    case 'href':
    case 'xlink:href':
      return tag === 'a' ? safeLinkUrl(value) : value.trim().startsWith('#') ? value : undefined
    default: return PAINT_ATTRS.has(name) && !isLocalPaint(value) ? undefined : value
  }
}

type Purifier = Pick<typeof DOMPurify, 'sanitize' | 'addHook'>

const same = (url: string) => url

/**
 * A filter for raw HTML on the given DOMPurify; the reader's own is `safeHtml`. Each address that stays goes
 * through `address`.
 */
export function createHtmlFilter(purifier: Purifier): (html: string, address?: (url: string) => string) => string {
  let current = same
  purifier.addHook('uponSanitizeAttribute', (node, data) => {
    if (!data.keepAttr) return
    const value = attributeValue(node.nodeName.toLowerCase(), data.attrName, data.attrValue)
    if (value === undefined) data.keepAttr = false
    else data.attrValue = ['href', 'xlink:href', 'src', 'poster'].includes(data.attrName) ? current(value) : value
  })
  return (html, address = same) => {
    current = address
    return purifier.sanitize(html, {
      ALLOWED_TAGS: [...HTML_TAGS, ...SVG_TAGS, '#text'],
      ALLOWED_ATTR: [...HTML_ATTRS, ...SVG_ATTRS],
      ALLOW_DATA_ATTR: true,
      ALLOW_ARIA_ATTR: true,
      ALLOW_UNKNOWN_PROTOCOLS: false,
      // Its check of ids and names would drop ordinary anchors such as id="images"; `attributeValue`
      // keeps out the ones that matter.
      SANITIZE_DOM: false,
    })
  }
}

let filter: ReturnType<typeof createHtmlFilter> | undefined

/** Raw HTML of a document with only the listed tags, attributes and addresses. */
export function safeHtml(html: string, address?: (url: string) => string): string {
  filter ??= createHtmlFilter(DOMPurify)
  return filter(html, address)
}

/** Whether raw content of this format is for the web page. Others (LaTeX, OpenXML, ...) are for other exports. */
export function isHtmlFormat(format: string): boolean {
  return format === 'html' || format === 'html4' || format === 'html5'
}
