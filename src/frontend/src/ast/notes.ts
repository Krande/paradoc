// Footnotes: finding a section's notes and numbering them through the document.
//
// Pandoc keeps a note's text inside the sentence that refers to it (a `Note` inline holding
// blocks). The reader shows a numbered mark there and the texts at the end of the section. The
// numbers run through the whole document, in reading order as in the HTML export, so a section's
// first number follows from the notes of the sections before it. Those are counted from the
// sections' data, whether or not they are rendered.
//
// No DOM imports: unit-tested under plain Node.
import type { Note, PandocBlock } from './types'

const cache = new WeakMap<object, Note[]>()

/** The notes in a section's blocks, in reading order. Computed once per `blocks` array. */
export function notesOf(blocks: PandocBlock[] | undefined): Note[] {
  if (!Array.isArray(blocks)) return []
  let notes = cache.get(blocks)
  if (!notes) {
    notes = []
    collect(blocks, notes)
    cache.set(blocks, notes)
  }
  return notes
}

function collect(node: unknown, out: Note[]): void {
  if (Array.isArray(node)) {
    for (const x of node) if (x && typeof x === 'object') collect(x, out)
    return
  }
  const { t, c } = node as { t?: string; c?: unknown }
  if (!c || typeof c !== 'object') return
  // An image's description is its alternative text. In a figure it repeats the caption, notes
  // included, and those are the caption's.
  if (t === 'Image') return
  // Cite: [citations, inlines] -- only the inlines are printed.
  if (t === 'Cite') return collect((c as unknown[])[1] ?? [], out)
  if (t === 'Note') out.push(node as Note)
  collect(c, out)
}

/**
 * The number of each section's first note, from the number of notes in each section. `undefined`
 * stands for a section that has not arrived: what follows it cannot be numbered yet, and gets no
 * number rather than one that would change.
 */
export function firstNoteNumbers(counts: (number | undefined)[]): (number | undefined)[] {
  let next: number | undefined = 1
  return counts.map((n) => {
    const first = next
    next = next === undefined || n === undefined ? undefined : next + n
    return first
  })
}
