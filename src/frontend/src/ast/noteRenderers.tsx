import React from 'react'
import type { Note, PandocBlock } from './types'
import { notesOf } from './notes'
import { revealElement, scrollToHeading } from '../components/readerNav'

interface SectionNotes {
  sectionId: string
  notes: Note[]
  /** Place of each note in `notes`. */
  places: Map<Note, number>
  /** Number of the section's first note; undefined while an earlier section has not arrived. */
  first: number | undefined
}

const NotesContext = React.createContext<SectionNotes | null>(null)

/** Gives the marks and the note list of one section their numbers. */
export function NotesProvider({ sectionId, blocks, first, children }: {
  sectionId: string
  blocks: PandocBlock[]
  first: number | undefined
  children: React.ReactNode
}) {
  const value = React.useMemo(() => {
    const notes = notesOf(blocks)
    return { sectionId, notes, places: new Map(notes.map((n, i) => [n, i])), first }
  }, [sectionId, blocks, first])
  return <NotesContext.Provider value={value}>{children}</NotesContext.Provider>
}

// Ids hold the note's place in its section, not its number, so they stay the same when the number
// is not known yet, and they cannot meet a heading's id.
const markId = (s: SectionNotes, i: number) => `fnref:${s.sectionId}:${i}`
const noteId = (s: SectionNotes, i: number) => `fn:${s.sectionId}:${i}`
const label = (s: SectionNotes, i: number) => (s.first === undefined ? '*' : String(s.first + i))

function goTo(e: React.MouseEvent, id: string) {
  e.preventDefault()
  void revealElement(id).then((el) => {
    if (!el) return
    scrollToHeading(el)
    el.focus({ preventScroll: true })
  })
}

const LINK = 'text-blue-600 dark:text-blue-400 hover:underline cursor-pointer'

/** The mark that stands in the text for a note. */
export function NoteMark({ note }: { note: Note }) {
  const s = React.useContext(NotesContext)
  const i = s?.places.get(note)
  if (!s || i === undefined) return null
  return (
    <sup>
      <a
        id={markId(s, i)}
        href={`#${noteId(s, i)}`}
        role="doc-noteref"
        aria-label={`Note ${label(s, i)}`}
        className={`px-0.5 ${LINK}`}
        onClick={(e) => goTo(e, noteId(s, i))}
      >
        {label(s, i)}
      </a>
    </sup>
  )
}

/**
 * The texts of a section's notes, for the end of the section. Each note is an element of its own
 * rather than an item of one list: the page view moves whole elements to the next sheet, and never
 * splits one.
 */
export function NoteList({ renderBlocks }: { renderBlocks: (blocks: PandocBlock[]) => React.ReactNode }) {
  const s = React.useContext(NotesContext)
  if (!s) return null
  return (
    <>
      {s.notes.map((note, i) => (
        <div
          key={`note-${i}`}
          id={noteId(s, i)}
          role="doc-footnote"
          tabIndex={-1}
          className={`paradoc-note text-sm focus:outline-none ${i === 0 ? 'mt-10' : 'mt-1'}`}
        >
          {i === 0 && (
            <div className="mb-2 pt-2 border-t border-gray-300 dark:border-gray-700 font-semibold text-gray-600 dark:text-gray-400">
              Notes
            </div>
          )}
          <div className="flex gap-2">
            <span className="shrink-0 min-w-5 text-right tabular-nums">{label(s, i)}.</span>
            <div className="min-w-0 flex-1">{renderBlocks(note.c)}</div>
            <a
              href={`#${markId(s, i)}`}
              role="doc-backlink"
              aria-label={`Back to the text of note ${label(s, i)}`}
              title="Back to the text"
              className={`shrink-0 self-start ${LINK}`}
              onClick={(e) => goTo(e, markId(s, i))}
            >
              ↩
            </a>
          </div>
        </div>
      ))}
    </>
  )
}
