import React, { useEffect, useMemo, useState } from 'react'
import { getTableData } from '../sections/store'
import { buildRows, filterRows, numberColumns, sortRows } from './tableRows'

interface TableRendererProps {
  tableKey: string
  docId?: string
}

export function TableRenderer({ tableKey, docId }: TableRendererProps) {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [tableData, setTableData] = useState<any>(null)
  const [sortColumn, setSortColumn] = useState<string | null>(null)
  const [sortAscending, setSortAscending] = useState(true)
  const [columnFilters, setColumnFilters] = useState<ReadonlyMap<number, string>>(new Map())
  const { columns, allRows } = useMemo(() => {
    const columns = numberColumns((tableData?.columns ?? []).map((c: any) => c.name))
    return { columns, allRows: buildRows(tableData?.cells ?? [], columns) }
  }, [tableData])

  useEffect(() => {
    if (!docId) return

    // Load table data from IndexedDB
    getTableData(docId, tableKey)
      .then(data => {
        if (data) {
          setTableData(data)
          // Set default sort if available
          if (data.default_sort) {
            setSortColumn(data.default_sort.column_name)
            setSortAscending(data.default_sort.ascending)
          }
          setError(null)
        } else {
          setError(`Table '${tableKey}' not found`)
        }
        setLoading(false)
      })
      .catch(err => {
        console.error('Error loading table data:', err)
        setError('Failed to load table data')
        setLoading(false)
      })
  }, [tableKey, docId])

  if (loading) {
    return (
      <div className="my-4 p-4 border border-gray-300 dark:border-gray-700 rounded bg-gray-50 dark:bg-gray-900">
        <div className="flex items-center justify-center">
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-blue-600"></div>
          <span className="ml-3 text-gray-600 dark:text-gray-400">Loading table...</span>
        </div>
      </div>
    )
  }

  if (error) {
    return (
      <div className="my-4 p-4 border border-red-300 rounded bg-red-50">
        <p className="text-red-600 font-semibold">Error loading table: {tableKey}</p>
        <p className="text-red-500 text-sm">{error}</p>
      </div>
    )
  }

  if (!tableData) return null

  const rows = filterRows(allRows, columnFilters)
  const sortNumber = sortColumn === null ? undefined : columns.get(sortColumn)
  if (sortNumber !== undefined) sortRows(rows, sortNumber, sortAscending)

  const handleSort = (columnName: string) => {
    if (sortColumn === columnName) {
      setSortAscending(!sortAscending)
    } else {
      setSortColumn(columnName)
      setSortAscending(true)
    }
  }

  const handleColumnFilter = (column: number, value: string) => {
    setColumnFilters(prev => new Map(prev).set(column, value))
  }

  return (
    <div className="my-4">
      {tableData.caption && (
        <p className="text-sm font-semibold mb-2">{tableData.caption}</p>
      )}

      <div className="overflow-x-auto border border-gray-300 dark:border-gray-700 rounded">
        <table className="min-w-full border-collapse bg-white dark:bg-gray-900">
          <thead className="bg-gray-100 dark:bg-gray-800">
            <tr>
              {tableData.show_index_default && (
                <th className="px-3 py-2 text-left border-b border-gray-300 dark:border-gray-700 font-semibold text-sm">
                  #
                </th>
              )}
              {tableData.columns.map((col: any, c: number) => (
                <th
                  key={col.name}
                  className="px-3 py-2 text-left border-b border-gray-300 dark:border-gray-700 font-semibold text-sm"
                >
                  <div className="flex flex-col gap-1">
                    <div
                      className="flex items-center cursor-pointer hover:bg-gray-200 dark:hover:bg-gray-700 -mx-3 -my-2 px-3 py-2 rounded select-none"
                      onClick={() => handleSort(col.name)}
                    >
                      <span>{col.name}</span>
                      {sortColumn === col.name && (
                        <span className="ml-1">
                          {sortAscending ? '↑' : '↓'}
                        </span>
                      )}
                    </div>
                    <input
                      type="text"
                      placeholder={`Filter ${col.name}...`}
                      value={columnFilters.get(c) ?? ''}
                      onChange={(e) => handleColumnFilter(c, e.target.value)}
                      onClick={(e) => e.stopPropagation()}
                      className="px-2 py-1 text-xs border border-gray-300 dark:border-gray-700 rounded w-full bg-white dark:bg-gray-900 text-gray-900 dark:text-gray-100 focus:outline-none focus:ring-1 focus:ring-blue-500"
                    />
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIdx) => (
              <tr
                key={rowIdx}
                className={
                  rowIdx % 2 === 0
                    ? 'bg-white dark:bg-gray-900'
                    : 'bg-gray-50 dark:bg-gray-800/50'
                }
              >
                {tableData.show_index_default && (
                  <td className="px-3 py-2 border-b border-gray-200 dark:border-gray-700 text-sm text-gray-600 dark:text-gray-400">
                    {rowIdx}
                  </td>
                )}
                {tableData.columns.map((col: any, c: number) => {
                  const value = row.cells[c]
                  return (
                    <td
                      key={col.name}
                      className="px-3 py-2 border-b border-gray-200 dark:border-gray-700 text-sm"
                    >
                      {value !== undefined ? String(value) : ''}
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <p className="text-xs text-gray-500 dark:text-gray-400 mt-2">
        Showing {rows.length} {rows.length === 1 ? 'row' : 'rows'}
      </p>
    </div>
  )
}

