// Unit tests for finding and numbering footnotes. Run with `npm test`.
import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { firstNoteNumbers, notesOf } from '../src/ast/notes.ts'

const str = (c: string) => ({ t: 'Str', c })
const para = (...c: unknown[]) => ({ t: 'Para', c })
const note = (text: string, ...more: unknown[]) => ({ t: 'Note', c: [para(str(text), ...more)] })
const attr = ['', [], []]
const cell = (...c: unknown[]) => [attr, { t: 'AlignDefault' }, 1, 1, [{ t: 'Plain', c }]]
const texts = (blocks: unknown[]) => notesOf(blocks as any).map((n: any) => n.c[0].c[0].c)

describe('notesOf', () => {
  it('finds notes at any depth, in reading order', () => {
    const table = {
      t: 'Table',
      c: [
        attr,
        [null, [{ t: 'Plain', c: [note('caption')] }]],
        [],
        [attr, [[attr, [cell(note('head'))]]]],
        [[attr, 0, [], [[attr, [cell(note('body'))]]]]],
        [attr, []],
      ],
    }
    const blocks = [
      { t: 'Header', c: [1, attr, [str('T'), note('title')]] },
      { t: 'BulletList', c: [[para({ t: 'Emph', c: [note('item')] })]] },
      table,
      para(str('x'), note('last')),
    ]
    assert.deepEqual(texts(blocks), ['title', 'item', 'caption', 'head', 'body', 'last'])
  })

  it('counts a note in a figure caption once, though the image repeats the caption', () => {
    const caption = () => [str('Cap'), note('figure')]
    const image = { t: 'Image', c: [attr, caption(), ['a.png', '']] }
    const figure = { t: 'Figure', c: [attr, [null, [{ t: 'Plain', c: caption() }]], [{ t: 'Plain', c: [image] }]] }
    assert.deepEqual(texts([figure]), ['figure'])
  })

  it('finds a note inside a note after it, and a citation’s printed notes only', () => {
    assert.deepEqual(texts([para(note('outer', note('inner')), note('next'))]), ['outer', 'inner', 'next'])
    const cite = { t: 'Cite', c: [[{ citationPrefix: [note('hidden')] }], [note('printed')]] }
    assert.deepEqual(texts([para(cite)]), ['printed'])
  })

  it('takes missing blocks as none, and walks the same blocks once', () => {
    assert.deepEqual(notesOf(undefined), [])
    const blocks = [para(note('a'))] as any
    assert.equal(notesOf(blocks), notesOf(blocks))
  })
})

describe('firstNoteNumbers', () => {
  it('runs through the document', () => {
    assert.deepEqual(firstNoteNumbers([2, 0, 3, 1]), [1, 3, 3, 6])
  })

  it('gives no number after a section that has not arrived', () => {
    assert.deepEqual(firstNoteNumbers([2, undefined, 3, 1]), [1, 3, undefined, undefined])
  })
})
