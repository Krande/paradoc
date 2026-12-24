import type { SectionMeta } from './types'

/**
 * The manifest entries that have a content bundle, in bundle order.
 *
 * The manifest lists every heading, for the outline. The content is split at level 1 headings only.
 * A document without one is a single bundle, under the id of its first heading.
 */
export function contentSections(sections: SectionMeta[]): SectionMeta[] {
  const top = sections.filter((s) => (s.level ?? 1) === 1)
  return top.length > 0 ? top : sections.slice(0, 1)
}
