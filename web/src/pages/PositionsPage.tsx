import { useState } from 'react'
import { LogOut } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { DataTable, type DataTableColumn } from '@/components/ui/data-table'
import { Pnl, Stat, toneOf } from '@/components/ui/kit'
import { ErrorLine, KV, ModeTag, Page, inputClass } from '@/components/ui/page'
import { Modal } from '@/components/ui/overlays'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import { toast } from '@/components/ui/toast'
import { post, type Position, type PositionsView } from '@/lib/api'
import { useApp } from '@/lib/app-context'
import { humanize, inr, istDate, num, pct, symbol } from '@/lib/format'
import { usePoll } from '@/lib/poll'

function ExitDialog({ p, onClose, onDone }: { p: Position; onClose: () => void; onDone: () => void }) {
  const { status } = useApp()
  const live = status?.mode === 'LIVE'
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)

  async function exit() {
    setBusy(true)
    try {
      const r = await post<{ exit_price: number; return_pct: number; status: string }>(`/api/positions/${p.id}/exit`, { password })
      toast(`${symbol(p.ticker)} closed @ ${num(r.exit_price)} (${pct(r.return_pct)} net)`, r.return_pct >= 0 ? 'success' : 'info')
      onDone()
      onClose()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Exit failed', 'error')
      setBusy(false)
    }
  }

  return (
    <Modal title={`Exit ${symbol(p.ticker)} now?`} onClose={onClose}>
      <div className="mb-3">
        <KV k="Entry" v={`${num(p.entry_price)} · ${istDate(p.entry_date)}`} />
        <KV k="Last price (FYERS)" v={num(p.ltp)} />
        <KV k="Net P&L if closed now" v={<Pnl value={p.unrealised_rs} />} />
        <KV k="Order" v={p.exec_mode === 'LIVE' ? 'Kite MARKET sell order' : 'paper: priced at FYERS last price'} />
      </div>
      <p className="mb-3 text-[11px] text-muted-foreground">
        Manual exits are recorded as <b>manual_exit</b> and reported separately in Performance so they don't distort the strategy's stats.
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
        <Button variant="danger" disabled={busy || (live && !password)} onClick={exit}>
          Exit position
        </Button>
      </div>
    </Modal>
  )
}

export function PositionsPage() {
  const { data, error, reload } = usePoll<PositionsView>('/api/positions', 30_000)
  const [exiting, setExiting] = useState<Position | null>(null)
  const d = data
  const prodCount = d?.positions.filter((p) => p.production).length ?? 0

  const cols: DataTableColumn<Position>[] = [
    {
      key: 'sym',
      header: 'Stock',
      mobileTitle: true,
      render: (p) => (
        <span className="flex items-center gap-2">
          <span className="font-mono font-semibold">{symbol(p.ticker)}</span>
          {p.production ? <ModeTag mode={p.exec_mode} /> : <Tag>legacy</Tag>}
          <span className="text-[10px] text-muted-foreground">{p.horizon_label}</span>
        </span>
      ),
    },
    { key: 'pat', header: 'Pattern', mobileHide: true, render: (p) => <span className="text-[11px]">{humanize(p.patterns)}</span> },
    { key: 'in', header: 'Entry', numeric: true, render: (p) => num(p.entry_price) },
    { key: 'ltp', header: 'LTP', numeric: true, render: (p) => num(p.ltp) },
    { key: 'pnl', header: 'Net P&L', numeric: true, render: (p) => <Pnl value={p.unrealised_rs} /> },
    { key: 'pp', header: 'Net %', numeric: true, render: (p) => <span className={toneOf(p.unrealised_pct) === 'loss' ? 'text-loss' : toneOf(p.unrealised_pct) === 'profit' ? 'text-profit' : ''}>{pct(p.unrealised_pct)}</span> },
    { key: 'tgt', header: 'Target', numeric: true, render: (p) => `${num(p.target_price)} (${pct(p.to_target_pct, 1)})` },
    { key: 'sl', header: 'Stop', numeric: true, render: (p) => `${num(p.sl_price)} (${pct(p.to_sl_pct, 1)})` },
    { key: 'gap', header: 'Gap exit <', numeric: true, hint: 'Next-morning gap-down level that triggers an exit at the 09:20 monitor', render: (p) => num(p.gap_exit_level) },
    { key: 'qty', header: 'Qty · value', numeric: true, mobileHide: true, render: (p) => `${p.quantity ?? '—'} · ${inr(p.position_value_used)}` },
    { key: 'held', header: 'Held', numeric: true, render: (p) => `${p.days_held}d` },
    {
      key: 'act',
      header: '',
      render: (p) => (
        <Button
          size="sm"
          variant="outline"
          onClick={(e) => {
            e.stopPropagation()
            setExiting(p)
          }}
        >
          <LogOut className="size-3.5" /> Exit
        </Button>
      ),
    },
  ]

  return (
    <Page title="Positions">
      <ErrorLine error={error} />
      <div className="grid shrink-0 grid-cols-2 gap-2 md:grid-cols-4">
        <Stat label="Open" value={d?.positions.length ?? 0} sub={`${prodCount} production`} />
        <Stat label="Unrealised (net)" value={<Pnl value={d?.unrealised_rs ?? 0} />} tone={toneOf(d?.unrealised_rs)} sub="after estimated charges" />
        <Stat label="Deployed" value={inr(d?.deployed_rs ?? 0)} sub={`${d?.positions.filter((p) => p.production).length ?? 0} production positions`} />
        <Stat label="Quotes" value={<Tag tone={d?.quotes_live ? 'profit' : 'warn'}>{d?.quotes_live ? 'FYERS LIVE' : 'NO QUOTES'}</Tag>} sub={d?.quotes_live ? (d.positions.length ? 'refreshes every 30 s' : 'FYERS connected · no open positions') : d?.fyers_ready ? 'FYERS connected but prices unavailable — retrying' : 'log in to FYERS for live prices'} />
      </div>
      <Panel title="Open positions" className="shrink-0">
        <DataTable columns={cols} rows={d?.positions ?? []} rowKey={(p) => p.id} emptyMessage="No open positions" />
      </Panel>
      {exiting ? <ExitDialog p={exiting} onClose={() => setExiting(null)} onDone={() => void reload()} /> : null}
    </Page>
  )
}
