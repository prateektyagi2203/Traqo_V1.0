import { useEffect, useState } from 'react'
import { Power } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Modal } from '@/components/ui/overlays'
import { Tag } from '@/components/ui/tag'
import { toast } from '@/components/ui/toast'
import { post, type LightKey, type LightState, type StatusView } from '@/lib/api'
import { useApp } from '@/lib/app-context'
import { istTime } from '@/lib/format'
import { cn } from '@/lib/utils'

export type Tone = 'profit' | 'warn' | 'loss' | 'muted'

export function Dot({ tone, className }: { tone: Tone; className?: string }) {
  const color = { profit: 'bg-profit', warn: 'bg-warn', loss: 'bg-loss', muted: 'bg-muted-foreground' }[tone]
  return <span className={cn('inline-block size-2 shrink-0 rounded-full', color, className)} />
}

export const lightTone = (s: LightState | undefined): Tone => (s === 'ok' ? 'profit' : s === 'warn' ? 'warn' : s === 'error' ? 'loss' : 'muted')

export function lightWord(key: LightKey, s: LightState | undefined): string {
  if (!s) return '—'
  if (key === 'kill_switch') return s === 'error' ? 'TRIPPED' : 'ARMED'
  if (key === 'fyers' || key === 'kite') return s === 'ok' ? 'OK' : s === 'off' ? 'N/A' : 'LOGIN'
  if (key === 'exit_watch') return { ok: 'LIVE', warn: 'WARN', error: 'DOWN', off: 'IDLE' }[s]
  return { ok: 'OK', warn: 'WARN', error: 'ALERT', off: 'IDLE' }[s]
}

export const LIGHT_ORDER: Array<{ key: LightKey; short: string }> = [
  { key: 'server', short: 'SERVER' },
  { key: 'fyers', short: 'FYERS' },
  { key: 'kite', short: 'KITE' },
  { key: 'bot', short: 'BOT' },
  { key: 'exit_watch', short: 'EXITS' },
  { key: 'kill_switch', short: 'RISK' },
]

const PHASE_LABEL: Record<string, string> = {
  WEEKEND: 'WEEKEND',
  HOLIDAY: 'HOLIDAY',
  PRE_MARKET: 'PRE-MARKET',
  MARKET_OPEN: 'MARKET OPEN',
  CLOSED: 'MARKET CLOSED',
}
export const phaseLabel = (p: string | undefined) => (p ? (PHASE_LABEL[p] ?? p) : '—')
export const phaseTone = (p: string | undefined): 'profit' | 'muted' | 'warn' => (p === 'MARKET_OPEN' ? 'profit' : p === 'PRE_MARKET' ? 'warn' : 'muted')

function useClock() {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000)
    return () => clearInterval(id)
  }, [])
  return now
}

function Item({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex h-full shrink-0 flex-col justify-center gap-0.5 border-l border-border px-3">
      <span className="panel-title text-[9px]">{label}</span>
      <div className="num flex items-center gap-1.5 text-[12px] font-medium">{children}</div>
    </div>
  )
}

function ModeTag({ status }: { status: StatusView | null }) {
  if (!status) return <Tag>—</Tag>
  return <Tag tone={status.mode === 'LIVE' ? 'loss' : 'info'}>{status.mode === 'LIVE' ? 'LIVE MONEY' : 'PAPER'}</Tag>
}

function useKillState() {
  const { status } = useApp()
  const ks = status?.lights.kill_switch
  return { manual: ks?.manual === true, blocked: ks?.state === 'error' }
}

export function StatusBar({ onUnauthenticated, setKillOpen }: { onUnauthenticated: () => void; setKillOpen: (v: boolean) => void }) {
  const { status } = useApp()
  const now = useClock()
  const { manual } = useKillState()
  return (
    <header className="flex h-11 shrink-0 items-stretch border-b border-border bg-panel">
      <div className="flex w-14 items-center justify-center">
        <img src="/traqo-logo.svg" alt="Traqo" className="size-7 rounded-md" />
      </div>
      <Item label="Mode">
        <ModeTag status={status} />
      </Item>
      <Item label="IST">{istTime(now)}</Item>
      <Item label="Phase">
        <Tag tone={phaseTone(status?.phase)}>{phaseLabel(status?.phase)}</Tag>
      </Item>
      <Item label="Next slot">{status?.next_slot ?? '—'}</Item>
      {LIGHT_ORDER.map(({ key, short }) => {
        const light = status?.lights[key]
        return (
          <Item key={key} label={short}>
            <span title={light?.detail} className="flex items-center gap-1.5">
              <Dot tone={lightTone(light?.state)} />
              {lightWord(key, light?.state)}
            </span>
          </Item>
        )
      })}
      <div className="ml-auto flex items-center gap-2 pr-3">
        <Button size="sm" variant="danger" onClick={() => setKillOpen(true)} disabled={manual} title="Hotkey: K">
          <Power className="size-4" /> {manual ? 'ENTRIES STOPPED' : 'STOP ENTRIES'}
        </Button>
        {status ? <LogoutButton onUnauthenticated={onUnauthenticated} /> : null}
      </div>
    </header>
  )
}

export function LogoutButton({ onUnauthenticated, className }: { onUnauthenticated: () => void; className?: string }) {
  return (
    <button
      type="button"
      onClick={async () => {
        try {
          await post('/web/logout')
        } finally {
          onUnauthenticated()
        }
      }}
      className={className ?? 'text-[11px] text-muted-foreground hover:text-foreground'}
    >
      LOG OUT
    </button>
  )
}

/** Compact phone header: logo, mode and the five health lights as chips. */
export function MobileHeader() {
  const { status } = useApp()
  const now = useClock()
  return (
    <header className="shrink-0 border-b border-border bg-panel pt-[env(safe-area-inset-top)]">
      <div className="flex items-center justify-between px-3 pb-1 pt-2">
        <div className="flex items-center gap-2">
          <img src="/traqo-logo.svg" alt="" className="size-7 rounded-md" />
          <div>
            <div className="text-[14px] font-bold leading-tight text-primary">Traqo</div>
            <div className="num text-[10px] text-muted-foreground">{istTime(now)} IST</div>
          </div>
        </div>
        <div className="flex flex-col items-end gap-1">
          <ModeTag status={status} />
          <span className="num text-[10px] text-muted-foreground">next {status?.next_slot ?? '—'}</span>
        </div>
      </div>
      <div className="flex gap-1.5 overflow-x-auto px-3 pb-2 pt-1 [scrollbar-width:none]">
        <Tag tone={phaseTone(status?.phase)}>{phaseLabel(status?.phase)}</Tag>
        {LIGHT_ORDER.map(({ key, short }) => {
          const light = status?.lights[key]
          return (
            <Tag key={key} tone={light?.state === 'ok' ? 'profit' : light?.state === 'error' ? 'loss' : light?.state === 'warn' ? 'warn' : 'muted'}>
              {short} {lightWord(key, light?.state)}
            </Tag>
          )
        })}
      </div>
    </header>
  )
}

/** Turns the manual kill-switch on. Turning it off (with a password in LIVE) is done from Settings. */
export function KillDialog({ onClose }: { onClose: () => void }) {
  const { reloadStatus } = useApp()
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)

  async function confirm() {
    setBusy(true)
    try {
      await post('/api/kill-switch', { on: true })
      toast('Kill-switch ON: the bot will not open new trades', 'success')
      reloadStatus()
      onClose()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Kill-switch failed', 'error')
      setBusy(false)
    }
  }

  return (
    <Modal title="Stop all new entries?" onClose={onClose}>
      <p className="mb-3 text-[12px] leading-relaxed text-muted-foreground">
        Blocks the bot from opening any new trade until you turn it back on in Settings. Open positions are <b>not</b> closed: the 09:20
        monitor still exits them at target, stop-loss or expiry. Use Positions → Exit to close one by hand.
      </p>
      <input
        autoFocus
        value={text}
        onChange={(e) => setText(e.target.value)}
        autoCapitalize="characters"
        autoCorrect="off"
        placeholder="Type STOP to confirm"
        className="num mb-3 h-10 w-full border border-input bg-background px-2 text-[16px] outline-none focus:border-primary md:h-8 md:text-[12px]"
      />
      <div className="flex justify-end gap-2">
        <Button variant="outline" onClick={onClose}>
          Cancel
        </Button>
        <Button variant="danger" disabled={text.trim().toUpperCase() !== 'STOP' || busy} onClick={confirm}>
          Stop entries
        </Button>
      </div>
    </Modal>
  )
}
