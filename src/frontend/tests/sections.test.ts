// Unit tests for which sections hold content, and for heading numbers. Run with `npm test`.
import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { contentSections } from '../src/ast/contentSections.ts'
import { calculateHeadingNumbers } from '../src/ast/headingNumbers.ts'

const manifest = (...levels: number[]) =>
  levels.map((level, index) => ({ id: `s${index}`, title: `S${index}`, index, level }))

describe('contentSections', () => {
  const ids = (...levels: number[]) => contentSections(manifest(...levels)).map((s) => s.id)

  it('are the level 1 headings', () => {
    assert.deepEqual(ids(2, 1, 2, 3, 1), ['s1', 's4'])
  })

  it('is the first heading when none is level 1', () => {
    assert.deepEqual(ids(2, 3, 2), ['s0'])
    assert.deepEqual(ids(3, 2), ['s0'])
    assert.deepEqual(ids(), [])
  })
})

describe('calculateHeadingNumbers', () => {
  const numbers = (sections: any[]) => Array.from(calculateHeadingNumbers(sections).values(), (n) => n.fullText)

  it('counts a missing level 1 heading as 0', () => {
    assert.deepEqual(numbers(manifest(2, 3, 2)), ['0.1', '0.1.1', '0.2'])
  })

  it('letters an appendix from its first level 1 heading, and counts on before it', () => {
    const all = [...manifest(1, 2), ...manifest(2, 1, 2, 1).map((s) => ({ ...s, id: `a${s.id}`, isAppendix: true }))]
    assert.deepEqual(numbers(all), ['1', '1.1', '1.2', 'APPENDIX A', 'A.1', 'APPENDIX B'])
    assert.deepEqual(numbers(all.filter((s) => s.level === 2)), ['0.1', '0.2', '0.3'])
  })
})
