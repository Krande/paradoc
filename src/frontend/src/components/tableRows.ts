// Rows of an interactive table: building them from the stored cells, filtering and sorting.
//
// A row keeps its position apart from its cells, and a cell is found by its column's number: a
// column may have any name, including "index", "constructor" and "__proto__".
//
// No DOM imports: unit-tested under plain Node.

export interface TableCell {
  row_index: number
  column_name: string
  value: unknown
}

export interface TableRow {
  /** Position of the row in the table's data. */
  position: number
  /** Cell values by column number. */
  cells: unknown[]
}

/** Each column's number by its name. */
export function numberColumns(names: string[]): Map<string, number> {
  return new Map(names.map((name, i) => [name, i]))
}

/** The table's rows in the order of their positions. */
export function buildRows(cells: TableCell[], columns: ReadonlyMap<string, number>): TableRow[] {
  const byPosition = new Map<number, TableRow>()
  let row: TableRow | undefined
  for (const cell of cells) {
    const column = columns.get(cell.column_name)
    if (column === undefined) continue
    // The cells of a row usually follow each other.
    if (row?.position !== cell.row_index) {
      row = byPosition.get(cell.row_index)
      if (!row) {
        row = { position: cell.row_index, cells: new Array(columns.size) }
        byPosition.set(cell.row_index, row)
      }
    }
    row!.cells[column] = cell.value
  }
  return Array.from(byPosition.values()).sort((a, b) => a.position - b.position)
}

/** A cell's text for filtering and sorting. Only a missing value is empty: 0 and false are not. */
export function cellText(value: unknown): string {
  return value === undefined || value === null ? '' : String(value)
}

/**
 * The rows whose cells contain every filter's text, ignoring case. `filters` holds texts by column
 * number. Always a new array.
 */
export function filterRows(rows: TableRow[], filters: ReadonlyMap<number, string>): TableRow[] {
  const active = Array.from(filters)
    .filter(([, text]) => text)
    .map(([column, text]) => [column, text.toLowerCase()] as const)
  return rows.filter((row) =>
    active.every(([column, text]) => cellText(row.cells[column]).toLowerCase().includes(text)),
  )
}

/** Sort `rows` in place by one column: as numbers where both values are, else as text. */
export function sortRows(rows: TableRow[], column: number, ascending: boolean): TableRow[] {
  const sign = ascending ? 1 : -1
  return rows.sort((a, b) => {
    const aText = cellText(a.cells[column])
    const bText = cellText(b.cells[column])
    const aNum = parseFloat(aText)
    const bNum = parseFloat(bText)
    if (!isNaN(aNum) && !isNaN(bNum)) return sign * (aNum - bNum)
    return sign * aText.localeCompare(bText)
  })
}
