import { CalendarClock, CircleAlert, CircleCheck, LoaderCircle } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import type { SlotClock } from '@/lib/api'

const WINDOW_SEC = 30 * 60

function dur(sec: number): string {
  const s = Math.max(0, Math.round(sec))
  const m = Math.floor(s / 60)
  return m > 0 ? `${m} min ${s % 60} s` : `${s} s`
}

const what = (kind: 'monitor' | 'scan' | null | undefined) => (kind === 'monitor' ? 'exit monitor' : 'scan')

function dayLabel(iso: string): string {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' })
}

type Tone = 'info' | 'ok' | 'bad' | 'muted'
const TONE: Record<Tone, string> = {
  info: 'border-primary/40 bg-primary/10 text-primary',
  ok: 'border-profit/40 bg-profit/10 text-profit',
  bad: 'border-loss/40 bg-loss/10 text-loss',
  muted: 'border-border bg-panel text-muted-foreground',
}

interface Shown {
  tone: Tone
  text: string
  icon: typeof CalendarClock
  spin?: boolean
  hot?: boolean
}

/** Everything is derived from the server's clock (server_epoch + time since receipt), so a wrong phone clock cannot skew it. */
function derive(c: SlotClock, nowSec: number): Shown | null {
  if (c.mode === 'off') return null
  if (c.mode === 'stopped') {
    return { tone: 'bad', icon: CircleAlert, text: 'Session stopped — bot is off until you press Start session (or tomorrow 09:20)' }
  }
  const delta = nowSec - c.server_epoch
  const elapsed = (c.elapsed_seconds ?? 0) + delta

  if (c.mode === 'running') {
    const label = `${c.slot ?? ''} ${what(c.kind)}`.trim()
    return c.starting
      ? { tone: 'info', icon: LoaderCircle, spin: true, hot: true, text: `${label} is starting…` }
      : { tone: 'info', icon: LoaderCircle, spin: true, hot: true, text: `${label} is running${c.elapsed_seconds != null ? ` · ${dur(elapsed)}` : ''}` }
  }

  if (c.mode === 'problem' && elapsed <= WINDOW_SEC) {
    const why = c.state === 'missed' ? 'did not run' : c.state === 'data_unavailable' ? 'could not run: FYERS data unavailable' : 'failed'
    return { tone: 'bad', icon: CircleAlert, text: `${c.slot} ${what(c.kind)} ${why} · ${Math.max(1, Math.round(elapsed / 60))} min ago` }
  }

  // Countdown: server-supplied target while in countdown mode, otherwise derived from the next slot once it is within 30 min.
  const target = c.mode === 'countdown' ? c.target_epoch : c.next?.today ? c.next.epoch : null
  const nextSlot = c.mode === 'countdown' ? c.slot : c.next?.slot
  const nextKind = c.mode === 'countdown' ? c.kind : c.next?.kind
  if (target != null) {
    const left = target - nowSec
    if (left <= 0) return { tone: 'info', icon: LoaderCircle, spin: true, hot: true, text: `${nextSlot} ${what(nextKind)} is starting…` }
    if (left <= WINDOW_SEC) return { tone: 'info', icon: CalendarClock, text: `Next ${what(nextKind)} ${nextSlot} in ${dur(left)}` }
  }

  if (c.mode === 'completed' && elapsed <= WINDOW_SEC) {
    const parts = [`${c.slot} ${what(c.kind)} completed`]
    if (c.run_seconds != null) parts.push(`run time ${dur(c.run_seconds)}`)
    if (c.kind === 'scan' && c.qualifying != null) parts.push(`${c.qualifying} qualifying · ${c.entered ?? 0} entered`)
    return { tone: 'ok', icon: CircleCheck, text: parts.join(' · ') }
  }

  if (!c.next) return null
  const when = c.next.today ? c.next.slot : `${c.next.slot} · ${dayLabel(c.next.date)}`
  return { tone: 'muted', icon: CalendarClock, text: `Next ${what(c.next.kind)} ${when}` }
}

/** Dashboard banner: running / 30-minute countdown / completed (30 min) / problem, else the static next slot. */
export function SlotClockBanner({ clock, reload }: { clock: SlotClock | null | undefined; reload: () => void }) {
  const [, setTick] = useState(0)
  const receivedAt = useRef(Date.now())
  const lastClock = useRef<SlotClock | null | undefined>(null)
  if (clock !== lastClock.current) {
    lastClock.current = clock
    receivedAt.current = Date.now()
  }

  const live = !!clock && clock.mode !== 'off'
  useEffect(() => {
    if (!live) return
    const id = setInterval(() => setTick((n) => n + 1), 1000)
    return () => clearInterval(id)
  }, [live])

  const nowSec = clock ? clock.server_epoch + (Date.now() - receivedAt.current) / 1000 : 0
  const shown = clock ? derive(clock, nowSec) : null

  // While a slot is starting/running, refresh often so the banner flips to "completed" soon after the run ends.
  const hot = !!shown?.hot
  useEffect(() => {
    if (!hot) return
    const id = setInterval(reload, 5000)
    return () => clearInterval(id)
  }, [hot, reload])

  if (!shown) return null
  const Icon = shown.icon
  return (
    <div className={`flex shrink-0 items-center gap-2 border px-3 py-2 text-[12px] font-medium ${TONE[shown.tone]}`} role="status" aria-live="off">
      <Icon className={`size-3.5 shrink-0 ${shown.spin ? 'animate-spin' : ''}`} />
      <span className="num">{shown.text}</span>
    </div>
  )
}
