// Unit tests for the interactive table's rows. Run with `npm test`.
import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { buildRows, filterRows, numberColumns, sortRows } from '../src/components/tableRows.ts'
import type { TableCell, TableRow } from '../src/components/tableRows.ts'

/** Rows of a table with these column names and values. */
function table(names: string[], values: unknown[][], order = (cells: TableCell[]) => cells): TableRow[] {
  const cells = values.flatMap((row, i) => row.map((value, c) => ({ row_index: i, column_name: names[c], value })))
  return buildRows(order(cells), numberColumns(names))
}

const column = (rows: TableRow[], c: number) => rows.map((r) => r.cells[c])

describe('buildRows', () => {
  it('orders rows by position, not by a column named "index" or "position"', () => {
    const names = ['index', 'position', 'name']
    const values = [[3, 9, 'x'], [1, 8, 'y'], [2, 7, 'z']]
    for (const order of [(c: TableCell[]) => c, (c: TableCell[]) => [...c].reverse()]) {
      assert.deepEqual(table(names, values, order).map((r) => r.cells), values)
    }
  })

  it('keeps cells of columns named like object members or numbers', () => {
    const names = ['__proto__', 'constructor', 'toString', '1', '0']
    const [row] = table(names, [names.map((n) => `v ${n}`)])
    assert.deepEqual(row.cells, names.map((n) => `v ${n}`))
  })

  it('leaves out cells of a column the table does not have', () => {
    const cells = [{ row_index: 0, column_name: 'a', value: 1 }, { row_index: 0, column_name: 'toString', value: 2 }]
    assert.deepEqual(buildRows(cells, numberColumns(['a']))[0].cells, [1])
  })
})

describe('filterRows', () => {
  const rows = table(['n', 'b'], [[0, true], [15, false], [null, true]])
  const filter = (c: number, text: string) => filterRows(rows, new Map([[c, text]])).map((r) => r.position)

  it('finds 0 and false', () => {
    assert.deepEqual(filter(0, '0'), [0])
    assert.deepEqual(filter(1, 'False'), [1])
  })

  it('takes a missing value as empty, and an empty filter as none', () => {
    assert.deepEqual(filter(0, 'null'), [])
    assert.deepEqual(filter(0, ''), [0, 1, 2])
  })
})

describe('sortRows', () => {
  it('sorts by the values of a column', () => {
    const rows = table(['index'], [[10], [9], [0]])
    assert.deepEqual(column(sortRows([...rows], 0, true), 0), [0, 9, 10])
    assert.deepEqual(column(sortRows([...rows], 0, false), 0), [10, 9, 0])
  })
})
