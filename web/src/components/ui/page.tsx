import * as React from 'react'

import { Tag } from '@/components/ui/tag'
import { isLoss, isWin } from '@/lib/format'
import { cn } from '@/lib/utils'

/** Scrollable page body with the standard title row. */
export function Page({ title, actions, children, className }: { title: string; actions?: React.ReactNode; children: React.ReactNode; className?: string }) {
  return (
    <div className={cn('flex h-full flex-col gap-2 overflow-auto p-2 pb-4', className)}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-lg font-semibold tracking-tight">{title}</h1>
        {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
      </div>
      {children}
    </div>
  )
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <div className="flex h-full min-h-16 items-center justify-center px-3 py-4 text-center text-[11px] text-muted-foreground">{children}</div>
}

export function ErrorLine({ error }: { error: string | null }) {
  return error ? <div className="border border-loss/40 bg-loss/10 px-3 py-1.5 text-[12px] text-loss">{error}</div> : null
}

export function StatusTag({ status }: { status: string }) {
  const tone = status === 'OPEN' ? 'info' : isWin(status) ? 'profit' : isLoss(status) ? 'loss' : 'muted'
  return <Tag tone={tone}>{status.replace(/_/g, ' ')}</Tag>
}

export function ModeTag({ mode }: { mode: string | null | undefined }) {
  if (!mode) return <Tag>legacy</Tag>
  return <Tag tone={mode === 'LIVE' ? 'loss' : 'info'}>{mode}</Tag>
}

export const inputClass =
  'h-9 border border-input bg-background px-2 text-[16px] outline-none focus:border-primary md:h-7 md:text-[12px]'

export function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="flex flex-col gap-0.5">
      <span className="panel-title text-[9px]">{label}</span>
      {children}
    </label>
  )
}

export function KV({ k, v }: { k: string; v: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-border/50 py-1 text-[12px]">
      <span className="text-muted-foreground">{k}</span>
      <span className="num text-right">{v}</span>
    </div>
  )
}
