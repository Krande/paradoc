import assert from 'node:assert/strict'
import { describe, it } from 'node:test'
import createDOMPurify from 'dompurify'
import { JSDOM } from 'jsdom'
import {
  createHtmlFilter,
  isHtmlFormat,
  safeClasses,
  safeId,
  safeImageUrl,
  safeLinkUrl,
  safeProps,
  safeStyle,
} from '../src/ast/safeHtml.ts'

const { window } = new JSDOM('')
const filter = createHtmlFilter(createDOMPurify(window as any))

/** Whether the filter leaves this HTML as the browser itself would write it. */
function stays(html: string) {
  const el = window.document.createElement('div')
  el.innerHTML = html
  assert.equal(filter(html), el.innerHTML)
  assert.equal(el.innerHTML, html, 'the test itself should be in the form the browser writes')
}

describe('raw HTML that stays', () => {
  for (const html of [
    'one<br>two<hr>',
    '<details open=""><summary>More</summary><p>Text</p></details>',
    'x<sup>2</sup> H<sub>2</sub>O <b>b</b> <i>i</i> <em>e</em> <strong>s</strong> <u>u</u> <s>s</s>',
    '<small>s</small> <mark>m</mark> <kbd>Ctrl</kbd> <code>c</code> <abbr title="long">l</abbr>',
    '<pre class="box">a\n b</pre><blockquote>q</blockquote><h2 id="part">Part</h2>',
    '<ul><li>a</li></ul><ol start="3"><li>b</li></ol><dl><dt>t</dt><dd>d</dd></dl>',
    '<table border="1"><thead><tr><th colspan="2" align="right">h</th></tr></thead><tbody><tr><td rowspan="2">a</td><td>b</td></tr></tbody></table>',
    '<figure><img src="files/a.png" width="50" height="40" alt="a"><figcaption>c</figcaption></figure>',
    '<a id="images"></a><a name="links"></a><a href="#images">up</a><a href="https://example.com/?a=1" target="_blank">e</a>',
    '<a href="mailto:a@example.com">m</a><a href="../other/page.html">r</a>',
    '<img src="data:image/png;base64,AAAA" alt="">',
    '<div class="note mt-4" id="n1" title="t" lang="en" dir="ltr" data-key="v" aria-label="l">d</div>',
    '<video src="files/a.mp4" controls="" width="300"></video>',
    '<svg viewBox="0 0 10 10" width="10"><defs><linearGradient id="g"><stop offset="0" stop-color="red"></stop></linearGradient></defs><rect width="5" height="5" fill="url(#g)" stroke="#000"></rect><text x="1" y="2">t</text></svg>',
  ]) {
    it(html.slice(0, 60), () => stays(html))
  }
})

describe('raw HTML that goes', () => {
  const cases: Array<[string, string]> = [
    ['<p>a</p><script>1</script>', '<p>a</p>'],
    ['<style>p { color: red }</style><p>a</p>', '<p>a</p>'],
    ['<img src="a.png" onerror="1">', '<img src="a.png">'],
    ['<details ontoggle="1" open=""><summary onclick="1">s</summary></details>', '<details open=""><summary>s</summary></details>'],
    ['<iframe src="a.html"></iframe><object data="a"></object><embed src="a">', ''],
    ['<base href="https://example.com/"><link rel="stylesheet" href="a.css"><meta charset="a">b', 'b'],
    ['<form action="a"><input name="n"><button>go</button><select><option>o</option></select></form>', 'goo'],
    ['<a href="javascript:1">a</a>', '<a>a</a>'],
    ['<a href=" java&#10;script&#58;1">a</a>', '<a>a</a>'],
    ['<a href="data:text/html,a">a</a>', '<a>a</a>'],
    ['<a href="tel:1">a</a>', '<a>a</a>'],
    ['<img src="data:image/svg+xml,a">', '<img>'],
    ['<img src="data:text/html,a">', '<img>'],
    ['<a target="other" rel="opener" href="a">a</a>', '<a href="a">a</a>'],
    ['<img name="images" src="a.png">', '<img src="a.png">'],
    ['<a id="__PARADOC_ASSET_BASE" href="https://example.com/">a</a>', '<a href="https://example.com/">a</a>'],
    ['<div class="fixed md:absolute p-2">a</div>', '<div class="p-2">a</div>'],
    ['<custom-tag>text</custom-tag>', 'text'],
    ['<svg><script>1</script><foreignObject><p>a</p></foreignObject></svg>', '<svg></svg>'],
    ['<svg><a href="#"><animate attributeName="href" to="javascript:1"></animate></a></svg>', '<svg><a href="#"></a></svg>'],
    ['<svg><use href="https://example.com/a.svg#b"></use><use href="#b"></use></svg>', '<svg><use></use><use href="#b"></use></svg>'],
    ['<svg><rect fill="url(https://example.com/a.svg#b)"></rect></svg>', '<svg><rect></rect></svg>'],
    ['<svg><a xlink:href="javascript:1"><text>t</text></a></svg>', '<svg><a><text>t</text></a></svg>'],
  ]
  for (const [html, expected] of cases) {
    it(html, () => assert.equal(filter(html), expected))
  }
})

describe('style', () => {
  it('keeps the look of an element', () => {
    const style = 'text-align: center; color: rgb(1, 2, 3); background-color: #ffe; width: calc(100% - 2em); margin: 0 auto; padding: 4px; border: 1px solid red; font-family: "A B", serif'
    assert.equal(safeStyle(style), style)
    assert.equal(safeStyle('COLOR:red !important;'), 'color: red')
  })
  it('drops what moves an element, loads a file or is written with escapes', () => {
    for (const style of [
      'position: fixed', 'top: 0', 'inset: 0', 'z-index: 9', 'transform: scale(9)', 'margin-top: -900px',
      'margin: calc(0px - 9em)', 'background: url(a.png)', 'background: URL (a.png)', 'background: u\\72l(a.png)',
      'background: image-set("a.png" 1x)', 'color: var(--x)', 'behavior: a', '--x: red', 'content: "a"',
      'background: url(data:image/png;base64,AAAA)',
    ]) {
      assert.equal(safeStyle(style), '', style)
    }
    assert.equal(safeStyle('position:fixed;color:red;background:url("a;b")'), 'color: red')
  })
  it('takes a long value in no time', () => {
    const start = Date.now()
    safeStyle(`width: ${'min('.repeat(5000)}{`)
    assert.ok(Date.now() - start < 1000)
  })
})

describe('addresses', () => {
  it('of links', () => {
    for (const ok of ['http://a', 'HTTPS://a', 'mailto:a@b', '//a/b', '/a', 'a/b:c', '#fig:one', '?a=b:c', '']) {
      assert.equal(safeLinkUrl(ok), ok)
    }
    for (const bad of ['javascript:1', 'JavaScript:1', ' javascript:1', 'java\tscript:1', '\u0001javascript:1', 'data:text/html,a', 'vbscript:1', 'blob:a', 'file:///a']) {
      assert.equal(safeLinkUrl(bad), undefined, bad)
    }
  })
  it('of images', () => {
    for (const ok of ['https://a/b.svg', 'files/a.svg?v=1', 'data:image/png;base64,AA', 'data:image/jpeg;base64,AA']) {
      assert.equal(safeImageUrl(ok), ok)
    }
    for (const bad of ['mailto:a@b', 'javascript:1', 'data:image/svg+xml,a', 'data:text/html,a']) {
      assert.equal(safeImageUrl(bad), undefined, bad)
    }
  })
})

describe('attributes of Pandoc elements', () => {
  it('become props only when they are listed', () => {
    assert.deepEqual(
      safeProps([
        ['width', '50%'], ['height', '3cm'], ['data-3d-key', 'k'], ['title', 't'], ['lang', 'en'], ['target', '_blank'],
        ['style', 'text-align: center; position: fixed'],
      ]),
      { width: '50%', height: '3cm', 'data-3d-key': 'k', title: 't', lang: 'en', target: '_blank', style: { textAlign: 'center' } },
    )
    const others = [
      'href', 'src', 'srcSet', 'srcset', 'onclick', 'onClick', 'dangerouslySetInnerHTML', 'children', 'key', 'ref', 'is',
      'className', 'class', 'id', 'formAction', 'xlinkHref', 'contentEditable', 'startFrom', 'constructor', '__proto__',
    ]
    assert.deepEqual(safeProps(others.map((k) => [k, 'v'])), {})
    assert.deepEqual(safeProps([['style', 'position: fixed'], ['target', 'other']]), {})
  })
  it('ids and classes', () => {
    assert.equal(safeId('fig:one'), 'fig:one')
    assert.equal(safeId('images'), 'images')
    assert.equal(safeId('__PARADOC_CONFIG__'), undefined)
    assert.equal(safeId('Plotly'), undefined)
    assert.deepEqual(safeClasses(['fixed', 'sm:sticky', 'fixed-width', 'unnumbered']), ['fixed-width', 'unnumbered'])
  })
})

it('only HTML formats are for the page', () => {
  assert.deepEqual(['html', 'html4', 'html5', 'tex', 'latex', 'openxml', 'HTML', ''].filter(isHtmlFormat), ['html', 'html4', 'html5'])
})

describe('the addresses that stay', () => {
  it('go through the function given for them, in this call only', () => {
    const html = '<a href="/x" title="/x">l</a><img src="/y"><a href="javascript:alert(1)">n</a>'
    const marked = '<a href="/x!" title="/x">l</a><img src="/y!"><a>n</a>'
    assert.equal(filter(html, (url) => `${url}!`), marked)
    assert.equal(filter(html), marked.replaceAll('!', ''))
  })
})
