import { Power, Square } from 'lucide-react'
import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { Modal } from '@/components/ui/overlays'
import { inputClass } from '@/components/ui/page'
import { toast } from '@/components/ui/toast'
import { post, type SessionStartResult } from '@/lib/api'
import { useApp } from '@/lib/app-context'

function StopDialog({ openPositions, onClose, onDone }: { openPositions: number; onClose: () => void; onDone: () => void }) {
  const [busy, setBusy] = useState(false)

  async function stop() {
    setBusy(true)
    try {
      await post('/api/session-stop', {})
      toast('Session stopped — the bot is off', 'success')
      onDone()
      onClose()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Could not stop the session', 'error')
      setBusy(false)
    }
  }

  return (
    <Modal title="Stop the session?" onClose={onClose}>
      <ul className="mb-3 list-disc space-y-1 pl-4 text-[12px] text-muted-foreground">
        <li>No scans, exit monitors or 60-second exit checks will run for the rest of today.</li>
        <li className={openPositions > 0 ? 'font-medium text-loss' : undefined}>
          {openPositions > 0
            ? `${openPositions} open position(s) will NOT be monitored — stop-loss and targets are not checked while stopped.`
            : 'You have no open positions right now.'}
        </li>
        <li>Pressing Start session resumes, runs the latest due slot and settles open positions at the live price.</li>
        <li>If you do not press Start, the bot resumes by itself on the next trading day at 09:20 IST.</li>
        <li>The dashboard stays online so you can start again.</li>
      </ul>
      <div className="flex justify-end gap-2">
        <Button variant="outline" onClick={onClose}>
          Cancel
        </Button>
        <Button variant="danger" disabled={busy} onClick={stop}>
          Stop session
        </Button>
      </div>
    </Modal>
  )
}

function StartDialog({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const { status } = useApp()
  const live = status?.mode === 'LIVE'
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)

  async function start() {
    setBusy(true)
    try {
      const r = await post<SessionStartResult>('/api/session-start', { password })
      const c = r.catch_up
      if (c?.queued) toast(`Session started — running the ${c.slot} slot now`, 'success')
      else toast(`Session started${c?.reason ? ` · ${c.reason}` : ''}`, 'success')
      onDone()
      onClose()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Could not start the session', 'error')
      setBusy(false)
    }
  }

  return (
    <Modal title="Start the session?" onClose={onClose}>
      <p className="mb-3 text-[12px] text-muted-foreground">
        The bot resumes now. The latest due slot runs immediately and open positions are settled at the live price within about a minute.
        {live ? ' LIVE mode: real Kite orders may be placed.' : ''}
      </p>
      {live ? (
        <input
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          placeholder="App password (required in LIVE)"
          className={`${inputClass} mb-3 w-full`}
        />
      ) : null}
      <div className="flex justify-end gap-2">
        <Button variant="outline" onClick={onClose}>
          Cancel
        </Button>
        <Button disabled={busy || (live && !password)} onClick={start}>
          Start session
        </Button>
      </div>
    </Modal>
  )
}

/** Dashboard bar: Stop session when the bot is on, Start session when it was stopped today. */
export function SessionBar({ reload }: { reload: () => void }) {
  const { status, reloadStatus } = useApp()
  const [dialog, setDialog] = useState<'stop' | 'start' | null>(null)
  const session = status?.session
  if (!session) return null

  const refresh = () => {
    reloadStatus()
    reload()
  }
  const stopped = session.stopped
  return (
    <div className={`flex shrink-0 flex-wrap items-center justify-between gap-2 border px-3 py-2 text-[12px] ${stopped ? 'border-loss/40 bg-loss/10' : 'border-border bg-panel'}`}>
      <span className={stopped ? 'font-medium text-loss' : 'text-muted-foreground'}>
        {stopped
          ? `Session stopped — bot is off${session.open_positions > 0 ? ` · ${session.open_positions} open position(s) NOT monitored` : ''}`
          : 'Session running'}
      </span>
      {stopped ? (
        <Button size="sm" onClick={() => setDialog('start')}>
          <Power className="h-3 w-3" />
          Start session
        </Button>
      ) : (
        <Button size="sm" variant="danger" onClick={() => setDialog('stop')}>
          <Square className="h-3 w-3" />
          Stop session
        </Button>
      )}
      {dialog === 'stop' ? <StopDialog openPositions={session.open_positions} onClose={() => setDialog(null)} onDone={refresh} /> : null}
      {dialog === 'start' ? <StartDialog onClose={() => setDialog(null)} onDone={refresh} /> : null}
    </div>
  )
}
