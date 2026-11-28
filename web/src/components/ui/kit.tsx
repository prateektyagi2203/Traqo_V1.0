import * as React from 'react'

import { inr } from '@/lib/format'
import { cn } from '@/lib/utils'

export function Pnl({ value, decimals = 0, className }: { value: number | null | undefined; decimals?: number; className?: string }) {
  if (value === null || value === undefined) return <span className={cn('num text-muted-foreground', className)}>—</span>
  const tone = value > 0 ? 'text-profit' : value < 0 ? 'text-loss' : 'text-muted-foreground'
  return <span className={cn('num', tone, className)}>{inr(value, decimals)}</span>
}

interface StatProps {
  label: string
  value: React.ReactNode
  sub?: React.ReactNode
  tone?: 'profit' | 'loss' | 'default'
  className?: string
}

export function Stat({ label, value, sub, tone = 'default', className }: StatProps) {
  const toneClass = tone === 'profit' ? 'text-profit' : tone === 'loss' ? 'text-loss' : 'text-foreground'
  return (
    <div className={cn('border border-border bg-panel p-3', className)}>
      <div className="panel-title">{label}</div>
      <div className={cn('num mt-1 text-xl font-semibold', toneClass)}>{value}</div>
      {sub ? <div className="mt-0.5 text-[11px] text-muted-foreground">{sub}</div> : null}
    </div>
  )
}

export function toneOf(n: number | null | undefined): 'profit' | 'loss' | 'default' {
  return n === null || n === undefined || n === 0 ? 'default' : n > 0 ? 'profit' : 'loss'
}

interface ChipProps {
  active: boolean
  onClick: () => void
  children: React.ReactNode
}

export function Chip({ active, onClick, children }: ChipProps) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'rounded-[2px] px-2 py-0.5 font-mono text-[10px] uppercase',
        active ? 'bg-primary text-primary-foreground' : 'border border-border text-muted-foreground hover:bg-accent',
      )}
    >
      {children}
    </button>
  )
}

export function Meter({ value, max, tone = 'warn' }: { value: number; max: number; tone?: 'warn' | 'loss' | 'profit' | 'info' }) {
  const ratio = max > 0 ? Math.max(0, Math.min(1, value / max)) : 0
  const color = { warn: 'bg-warn', loss: 'bg-loss', profit: 'bg-profit', info: 'bg-ml' }[tone]
  return (
    <div className="h-1.5 w-full bg-muted">
      <div className={cn('h-full', color)} style={{ width: `${ratio * 100}%` }} />
    </div>
  )
}
