import { Play } from 'lucide-react'
import { useEffect, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Modal } from '@/components/ui/overlays'
import { inputClass } from '@/components/ui/page'
import { toast } from '@/components/ui/toast'
import { post, type CatchUp } from '@/lib/api'
import { useApp } from '@/lib/app-context'

const WATCH_MS = 5 * 60_000

function ConfirmDialog({ info, onClose, onStarted }: { info: CatchUp; onClose: () => void; onStarted: () => void }) {
  const { status } = useApp()
  const live = status?.mode === 'LIVE'
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const monitor = info.kind === 'monitor'

  async function start() {
    setBusy(true)
    try {
      await post('/api/run-missed', { slot: info.slot, password })
      toast(`${info.slot} ${monitor ? 'monitor' : 'scan'} started — results appear here in a minute or two`, 'success')
      onStarted()
      onClose()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Could not start the run', 'error')
      setBusy(false)
    }
  }

  return (
    <Modal title={`Run the missed ${info.slot} ${monitor ? 'monitor' : 'scan'} now?`} onClose={onClose}>
      <p className="mb-3 text-[12px] text-muted-foreground">
        {monitor
          ? 'This runs the exit monitor only (gap-down exits, stop-loss / target checks). No new entries.'
          : `This runs the ${info.slot} slot exactly like the automatic run: same filters, ranking, daily budget and kill-switch. ${
              status?.mode === 'LIVE' ? 'Real Kite orders will be placed for any entries.' : 'Paper mode: entries are recorded only.'
            }`}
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
          Run now
        </Button>
      </div>
    </Modal>
  )
}

/** Active only while the server says the latest due slot was missed/failed; otherwise greyed out with the reason. */
export function RunMissedButton({ info, reload, size = 'default' }: { info: CatchUp | null | undefined; reload: () => void; size?: 'default' | 'sm' }) {
  const [open, setOpen] = useState(false)
  const [watchUntil, setWatchUntil] = useState(0)

  // After a start, refresh quickly so the button greys out and the slot card turns to "done".
  useEffect(() => {
    if (!watchUntil) return
    const id = setInterval(() => {
      if (Date.now() > watchUntil) {
        setWatchUntil(0)
        return
      }
      reload()
    }, 5_000)
    return () => clearInterval(id)
  }, [watchUntil, reload])

  const active = !!info?.eligible
  const label = info?.running ? 'Running…' : info?.kind === 'monitor' ? 'Run missed monitor' : 'Run missed scan'
  return (
    <>
      <Button size={size} disabled={!active} onClick={() => setOpen(true)} title={active ? undefined : (info?.reason ?? 'Checking…')}>
        <Play className="h-3 w-3" />
        {label}
      </Button>
      {open && info ? <ConfirmDialog info={info} onClose={() => setOpen(false)} onStarted={() => { setWatchUntil(Date.now() + WATCH_MS); reload() }} /> : null}
    </>
  )
}

/** Slim bar: the reason text is always visible so a greyed button is never a mystery. */
export function RunMissedBar({ info, reload }: { info: CatchUp | null | undefined; reload: () => void }) {
  if (!info) return null
  const active = info.eligible
  return (
    <div className={`flex shrink-0 flex-wrap items-center justify-between gap-2 border px-3 py-2 text-[12px] ${active ? 'border-warn bg-warn/10' : 'border-border bg-panel'}`}>
      <span className={active ? 'font-medium text-warn' : 'text-muted-foreground'}>
        {active ? `The ${info.slot} ${info.kind === 'monitor' ? 'monitor' : 'scan'} did not run automatically.` : (info.reason ?? '')}
      </span>
      <RunMissedButton info={info} reload={reload} size="sm" />
    </div>
  )
}
