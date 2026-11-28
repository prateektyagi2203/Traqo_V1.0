import * as React from 'react'

import { useIsMobile } from '@/lib/media'
import { cn } from '@/lib/utils'

export interface DataTableColumn<T> {
  key: string
  header: string
  align?: 'left' | 'right'
  numeric?: boolean
  hint?: string
  mobileHide?: boolean
  mobileTitle?: boolean
  render: (row: T) => React.ReactNode
}

interface DataTableProps<T> {
  columns: DataTableColumn<T>[]
  rows: T[]
  rowKey: (row: T) => string | number
  emptyMessage?: string
  onRowClick?: (row: T) => void
  selectedKey?: string | number | null
  rowClassName?: (row: T) => string | undefined
}

export function DataTable<T>({ columns, rows, rowKey, emptyMessage = 'No data', onRowClick, selectedKey, rowClassName }: DataTableProps<T>) {
  const mobile = useIsMobile()
  if (rows.length === 0) {
    return <div className="flex h-full min-h-16 items-center justify-center text-[11px] text-muted-foreground">{emptyMessage}</div>
  }
  if (mobile) {
    const title = columns.find((col) => col.mobileTitle) ?? columns[0]
    const fields = columns.filter((col) => col !== title && !col.mobileHide)
    return (
      <div>
        {rows.map((row) => {
          const key = rowKey(row)
          return (
            <div
              key={key}
              onClick={onRowClick ? () => onRowClick(row) : undefined}
              className={cn('border-b border-border/60 px-3 py-2.5', onRowClick && 'cursor-pointer active:bg-accent', selectedKey === key && 'bg-accent', rowClassName?.(row))}
            >
              <div className="mb-1.5 text-[13px]">{title.render(row)}</div>
              <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-[12px]">
                {fields.map((col) => (
                  <div key={col.key} className="flex items-baseline justify-between gap-2">
                    <span className="text-[10px] uppercase tracking-wide text-muted-foreground">{col.header}</span>
                    <span className="num text-right">{col.render(row)}</span>
                  </div>
                ))}
              </div>
            </div>
          )
        })}
      </div>
    )
  }
  return (
    <table className="w-full border-collapse text-[12px]">
      <thead className="sticky top-0 z-10 bg-panel">
        <tr>
          {columns.map((col) => (
            <th key={col.key} title={col.hint} className={cn('panel-title whitespace-nowrap border-b border-border px-3 py-1.5 text-left', col.align === 'right' && 'text-right', col.hint && 'cursor-help')}>
              {col.header}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => {
          const key = rowKey(row)
          return (
            <tr
              key={key}
              onClick={onRowClick ? () => onRowClick(row) : undefined}
              className={cn('border-b border-border/50', onRowClick && 'cursor-pointer hover:bg-accent', selectedKey === key && 'bg-accent', rowClassName?.(row))}
            >
              {columns.map((col) => (
                <td key={col.key} className={cn('whitespace-nowrap px-3 py-1.5', (col.align === 'right' || col.numeric) && 'num text-right')}>
                  {col.render(row)}
                </td>
              ))}
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}
