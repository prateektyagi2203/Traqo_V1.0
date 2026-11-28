import * as React from 'react'

import { cn } from '@/lib/utils'

interface PanelProps extends React.HTMLAttributes<HTMLDivElement> {
  title?: string
  headerRight?: React.ReactNode
  bodyClassName?: string
}

export function Panel({ title, headerRight, className, bodyClassName, children, ...props }: PanelProps) {
  return (
    <div className={cn('flex min-h-0 flex-col overflow-hidden border border-border bg-panel', className)} {...props}>
      {title ? (
        <div className="flex h-8 shrink-0 items-center justify-between border-b border-border px-3">
          <span className="panel-title">{title}</span>
          {headerRight}
        </div>
      ) : null}
      <div className={cn('min-h-0 flex-1 overflow-auto', bodyClassName)}>{children}</div>
    </div>
  )
}
