import { useEffect, useState } from 'react'
import { BellRing, Download, LogIn, Power, Trash2 } from 'lucide-react'

import { LogoutButton } from '@/components/shell/StatusBar'
import { Button } from '@/components/ui/button'
import { ErrorLine, KV, Page, inputClass } from '@/components/ui/page'
import { Modal } from '@/components/ui/overlays'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import { toast } from '@/components/ui/toast'
import { del, get, post, put, type BrokerState, type NotificationPrefs, type SettingsView } from '@/lib/api'
import { useApp } from '@/lib/app-context'
import { useBrokerLogin, type Broker } from '@/lib/brokers'
import { humanize, inr, istDateTime } from '@/lib/format'
import { usePoll } from '@/lib/poll'
import { usePush } from '@/lib/push'
import { isIos, isStandalone, promptInstall, usePwa } from '@/lib/pwa'

const BROKER_TEXT: Record<Broker, { name: string; role: string }> = {
  fyers: { name: 'FYERS', role: 'Market data for scans, quotes and exits (required every trading day; token expires daily)' },
  kite: { name: 'Zerodha Kite', role: 'Order execution — needed only in LIVE mode' },
}

function BrokerRow({ broker, state, onChanged }: { broker: Broker; state: BrokerState; onChanged: () => void }) {
  const { login, busy } = useBrokerLogin(broker, state !== 'logged_in' && state !== 'not_configured')
  useEffect(() => {
    const onVisible = () => !document.hidden && onChanged()
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [onChanged])
  return (
    <div className="flex flex-col gap-2 border-b border-border/50 px-3 py-2.5 sm:flex-row sm:items-center">
      <div className="flex-1">
        <div className="flex items-center gap-2 text-[13px] font-semibold">
          {BROKER_TEXT[broker].name}
          <Tag tone={state === 'logged_in' ? 'profit' : state === 'not_configured' ? 'muted' : 'warn'}>{humanize(state)}</Tag>
        </div>
        <div className="text-[11px] text-muted-foreground">{BROKER_TEXT[broker].role}</div>
      </div>
      {state === 'not_configured' ? (
        <span className="text-[11px] text-muted-foreground">Add the API keys to the server .env</span>
      ) : (
        <Button size="sm" variant={state === 'logged_in' ? 'outline' : 'default'} onClick={() => void login()} disabled={busy}>
          <LogIn className="size-4" /> {state === 'logged_in' ? 'Re-login' : 'Log in'}
        </Button>
      )}
    </div>
  )
}

function ResumeDialog({ live, onClose, onDone }: { live: boolean; onClose: () => void; onDone: () => void }) {
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  async function resume() {
    setBusy(true)
    try {
      await post('/api/kill-switch', { on: false, password })
      toast('Manual stop cleared — entries allowed (automatic checks still apply)', 'success')
      onDone()
      onClose()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Failed', 'error')
      setBusy(false)
    }
  }
  return (
    <Modal title="Allow new entries again?" onClose={onClose}>
      <p className="mb-3 text-[12px] text-muted-foreground">
        Clears the manual stop. The automatic kill-switch (rolling profit factor and drawdown) keeps blocking entries if it is tripped.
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
        <Button disabled={busy || (live && !password)} onClick={resume}>
          Allow entries
        </Button>
      </div>
    </Modal>
  )
}

function PushPanel() {
  const push = usePush()
  const [prefs, setPrefs] = useState<NotificationPrefs | null>(null)
  useEffect(() => {
    get<NotificationPrefs>('/api/notifications/prefs').then(setPrefs).catch(() => {})
  }, [])

  async function toggle(kind: string) {
    if (!prefs) return
    const categories = { ...prefs.categories, [kind]: !prefs.categories[kind] }
    setPrefs({ ...prefs, categories })
    try {
      await put('/api/notifications/prefs', { categories })
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Could not save', 'error')
    }
  }

  const statusText: Record<string, string> = {
    loading: 'Checking…',
    unsupported: 'This browser does not support push notifications.',
    'ios-needs-install': 'On iPhone, add Traqo to the Home Screen first (Share → Add to Home Screen), then open it from there.',
    'server-disabled': 'Push is not configured on the server (VAPID keys missing).',
    denied: 'Notifications are blocked. Allow them in the browser / phone settings for this site.',
    off: 'Off on this device.',
    on: 'On for this device.',
  }

  return (
    <Panel title="Notifications">
      <div className="flex flex-col gap-2 p-3">
        <div className="flex flex-wrap items-center gap-2">
          <Tag tone={push.status === 'on' ? 'profit' : 'muted'}>{push.status === 'on' ? 'PUSH ON' : 'PUSH OFF'}</Tag>
          <span className="flex-1 text-[12px] text-muted-foreground">{statusText[push.status]}</span>
          {push.status === 'off' ? (
            <Button size="sm" onClick={() => void push.enable()} disabled={push.busy}>
              <BellRing className="size-4" /> Enable
            </Button>
          ) : null}
          {push.status === 'on' ? (
            <>
              <Button size="sm" variant="outline" onClick={() => void push.sendTest()}>
                Send test
              </Button>
              <Button size="sm" variant="ghost" onClick={() => void push.disable()} disabled={push.busy}>
                Turn off
              </Button>
            </>
          ) : null}
        </div>
        <ErrorLine error={push.error} />
        {prefs ? (
          <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-2">
            {Object.keys(prefs.categories).map((kind) => (
              <label key={kind} className="flex items-center justify-between gap-2 border-b border-border/50 py-1.5 text-[12px]">
                {prefs.labels[kind] ?? humanize(kind)}
                <input type="checkbox" className="size-4 accent-[var(--primary)]" checked={prefs.categories[kind]} onChange={() => void toggle(kind)} />
              </label>
            ))}
          </div>
        ) : null}
        <p className="text-[10px] text-muted-foreground">Categories apply to all devices. Every notification is also kept in the Alerts inbox.</p>
      </div>
    </Panel>
  )
}

function InstallPanel() {
  const { canInstall } = usePwa()
  const standalone = isStandalone()
  return (
    <Panel title="Install app">
      <div className="flex flex-wrap items-center gap-2 p-3 text-[12px]">
        {standalone ? (
          <span className="text-muted-foreground">Running as an installed app.</span>
        ) : canInstall ? (
          <>
            <span className="flex-1 text-muted-foreground">Install Traqo on this device for a full-screen app and push alerts.</span>
            <Button size="sm" onClick={() => void promptInstall()}>
              <Download className="size-4" /> Install
            </Button>
          </>
        ) : isIos() ? (
          <span className="text-muted-foreground">
            In Safari tap <b>Share</b> → <b>Add to Home Screen</b>.
          </span>
        ) : (
          <span className="text-muted-foreground">Use the browser menu → Install app / Add to Home screen.</span>
        )}
      </div>
    </Panel>
  )
}

export function SettingsPage({ setKillOpen }: { setKillOpen: (v: boolean) => void }) {
  const { status, reloadStatus, onUnauthenticated } = useApp()
  const { data, error, reload } = usePoll<SettingsView>('/api/settings', 60_000)
  const [resumeOpen, setResumeOpen] = useState(false)
  const ks = status?.lights.kill_switch
  const manual = ks?.manual === true
  const s = data

  const refresh = () => {
    void reload()
    reloadStatus()
  }

  async function revoke(id: string) {
    try {
      await del(`/api/devices/${id}`)
      toast('Device signed out', 'success')
      if (id === s?.current_device) onUnauthenticated()
      else void reload()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Failed', 'error')
    }
  }

  return (
    <Page title="Settings">
      <ErrorLine error={error} />
      <div className="grid shrink-0 grid-cols-1 gap-2 lg:grid-cols-2">
        <Panel title="Broker connections">
          {s ? (
            <>
              <BrokerRow broker="fyers" state={s.brokers.fyers.state} onChanged={refresh} />
              <BrokerRow broker="kite" state={s.brokers.kite.state} onChanged={refresh} />
            </>
          ) : null}
          <p className="px-3 py-2 text-[10px] text-muted-foreground">Both brokers issue tokens that expire every day. Log in to FYERS before 09:15 IST.</p>
        </Panel>

        <Panel title="Kill-switch">
          <div className="flex flex-col gap-2 p-3">
            <div className="flex items-center gap-2">
              <Tag tone={ks?.state === 'error' ? 'loss' : 'profit'}>{ks?.state === 'error' ? 'ENTRIES BLOCKED' : 'ENTRIES ALLOWED'}</Tag>
              {manual ? <Tag tone="warn">MANUAL STOP</Tag> : null}
            </div>
            <div className="text-[12px] text-muted-foreground">{ks?.detail ?? '—'}</div>
            <KV k="Rolling PF" v={`${typeof ks?.rolling_pf === 'number' ? ks.rolling_pf.toFixed(2) : '—'} (min ${s?.kill_switch.min_pf ?? '—'} over last ${s?.kill_switch.rolling_n ?? '—'})`} />
            <KV k="Drawdown" v={`${typeof ks?.drawdown_pct === 'number' ? ks.drawdown_pct.toFixed(2) : '—'}% (max ${s?.kill_switch.max_dd_pct ?? '—'}%)`} />
            <div className="flex gap-2 pt-1">
              {manual ? (
                <Button size="sm" onClick={() => setResumeOpen(true)}>
                  Allow entries
                </Button>
              ) : (
                <Button size="sm" variant="danger" onClick={() => setKillOpen(true)}>
                  <Power className="size-4" /> Stop new entries
                </Button>
              )}
            </div>
          </div>
        </Panel>

        <PushPanel />
        <InstallPanel />

        <Panel title={`Strategy · ${s?.strategy.name ?? ''} (read-only)`}>
          {s ? (
            <div className="px-3 py-1">
              <KV k="Mode" v={<Tag tone={s.mode === 'LIVE' ? 'loss' : 'info'}>{s.mode}</Tag>} />
              <KV k="Capital" v={inr(s.capital)} />
              <KV k="Horizons" v={s.strategy.horizons.join(', ')} />
              <KV k="Min confidence" v={s.strategy.min_confidence} />
              <KV k="Position size" v={`${inr(s.sizing.core)} core · ${inr(s.sizing.reduced)} reduced · ${inr(s.sizing.ramp)} for first ${s.sizing.ramp_trades} trades`} />
              {s.sizing.uncapped ? (
                <KV k="Scan slots" v={Object.keys(s.schedule.slots).join('  ')} />
              ) : (
                <>
                  <KV k="Max entries / day" v={s.sizing.max_trades_per_day} />
                  <KV k="Slots (budget)" v={Object.entries(s.schedule.slots).map(([t, b]) => `${t}·${b}`).join('  ')} />
                </>
              )}
              <KV k="Exit monitor" v={`${s.schedule.monitor} · gap exit ≥ ${s.schedule.gap_exit_pct}%`} />
              {!s.sizing.uncapped && <KV k="Core-only before" v={s.schedule.core_only_before} />}
              <KV k="Entry cut-off" v={s.schedule.entry_cutoff} />
              <KV k="Go-live gate" v={`≥ ${s.gate.min_trades} trades · PF ≥ ${s.gate.min_pf} · ≥ ${s.gate.min_days} days`} />
              <div className="py-1.5 text-[11px]">
                <div className="text-muted-foreground">Core patterns</div>
                <div className="flex flex-wrap gap-1 pt-0.5">
                  {s.strategy.core_patterns.map((p) => (
                    <Tag key={p} tone="primary">
                      {humanize(p)}
                    </Tag>
                  ))}
                </div>
                <div className="mt-1.5 text-muted-foreground">Blocked patterns / sectors</div>
                <div className="flex flex-wrap gap-1 pt-0.5">
                  {[...s.strategy.blocked_patterns, ...s.strategy.blocked_sectors].map((p) => (
                    <Tag key={p}>{humanize(p)}</Tag>
                  ))}
                </div>
              </div>
              <p className="pb-2 text-[10px] text-muted-foreground">Change these in trading_config.py on the server (by design not editable from the phone).</p>
            </div>
          ) : null}
        </Panel>

        <Panel title="Signed-in devices">
          {(s?.devices ?? []).map((d) => (
            <div key={d.id} className="flex items-center gap-2 border-b border-border/50 px-3 py-2 text-[12px]">
              <div className="flex-1">
                <div className="font-medium">
                  {d.label || 'Device'} {d.id === s?.current_device ? <Tag tone="info">this device</Tag> : null}{' '}
                  {d.push_enabled ? <Tag tone="profit">push</Tag> : null}
                </div>
                <div className="text-[10px] text-muted-foreground">last seen {istDateTime(d.last_seen)}</div>
              </div>
              <Button size="sm" variant="ghost" title="Sign out this device" onClick={() => void revoke(d.id)}>
                <Trash2 className="size-4" />
              </Button>
            </div>
          ))}
          {s && !s.auth_required ? <p className="px-3 py-2 text-[11px] text-warn">Auth is disabled (no APP_PASSWORD on the server) — set one before exposing this to the internet.</p> : null}
          <div className="flex items-center justify-between px-3 py-2 text-[11px] text-muted-foreground">
            <span>Version {status?.version ?? '—'}</span>
            {s?.auth_required ? <LogoutButton onUnauthenticated={onUnauthenticated} className="text-[12px] font-semibold text-loss" /> : null}
          </div>
        </Panel>
      </div>
      {resumeOpen ? <ResumeDialog live={s?.mode === 'LIVE'} onClose={() => setResumeOpen(false)} onDone={refresh} /> : null}
    </Page>
  )
}
