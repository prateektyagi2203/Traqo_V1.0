import { useEffect, useState } from 'react'
import { Download } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { DataTable, type DataTableColumn } from '@/components/ui/data-table'
import { Pnl } from '@/components/ui/kit'
import { ErrorLine, Field, KV, ModeTag, Page, StatusTag, inputClass } from '@/components/ui/page'
import { SideSheet } from '@/components/ui/overlays'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import { toast } from '@/components/ui/toast'
import { put, qs, type Scope, type Trade } from '@/lib/api'
import { humanize, inr, istDate, num, pct, plainPct, symbol } from '@/lib/format'
import { usePoll } from '@/lib/poll'

const PAGE_SIZE = 50
const SCOPES: Array<{ id: Scope; label: string }> = [
  { id: 'prod', label: 'Production (paper+live)' },
  { id: 'paper', label: 'Paper only' },
  { id: 'live', label: 'Live only' },
  { id: 'legacy', label: 'Legacy (pre-production)' },
  { id: 'all', label: 'All' },
]
const QUICK_TAGS = ['followed-plan', 'early-exit', 'gap-down', 'news', 'mistake', 'great-setup']

function TradeSheet({ t, onClose, onSaved }: { t: Trade; onClose: () => void; onSaved: () => void }) {
  const [note, setNote] = useState(t.journal?.note ?? '')
  const [tags, setTags] = useState<string[]>(t.journal?.tags ?? [])
  const [busy, setBusy] = useState(false)

  async function save() {
    setBusy(true)
    try {
      await put(`/api/trades/${t.id}/note`, { note, tags })
      toast('Journal saved', 'success')
      onSaved()
    } catch (e) {
      toast(e instanceof Error ? e.message : 'Save failed', 'error')
    } finally {
      setBusy(false)
    }
  }

  const toggle = (tag: string) => setTags((cur) => (cur.includes(tag) ? cur.filter((x) => x !== tag) : [...cur, tag]))

  return (
    <SideSheet title={`${symbol(t.ticker)} · #${t.id}`} onClose={onClose}>
      <div className="mb-3 flex flex-wrap gap-1.5">
        <StatusTag status={t.status} />
        <ModeTag mode={t.exec_mode} />
        <Tag>{t.horizon_label}</Tag>
        {t.confidence ? <Tag>{t.confidence}</Tag> : null}
      </div>
      <KV k="Pattern" v={humanize(t.patterns)} />
      <KV k="Sector" v={t.sector ?? '—'} />
      <KV k="Entry" v={`${num(t.entry_price)} · ${istDate(t.entry_date)}${t.entry_scan_time ? ` ${t.entry_scan_time}` : ''}`} />
      <KV k="Target / Stop" v={`${num(t.target_price)} / ${num(t.sl_price)}`} />
      <KV k="Exit" v={t.exit_price ? `${num(t.exit_price)} · ${istDate(t.exit_date)}${t.exit_time ? ` ${t.exit_time.slice(0, 5)}` : ''} · ${humanize(t.exit_reason)}` : 'open'} />
      <KV k="Qty · value" v={`${t.quantity ?? '—'} · ${inr(t.position_value_used)}`} />
      <KV k="Gross %" v={pct(t.gross_return_pct)} />
      <KV k="Charges" v={t.charges_rs !== undefined ? `${inr(t.charges_rs, 2)} (${num(t.cost_pct, 3)}%)` : '—'} />
      <KV k="Net %" v={pct(t.actual_return_pct)} />
      <KV k="Net ₹" v={<Pnl value={t.net_pnl_rs ?? null} decimals={2} />} />
      <KV k="Predicted win rate" v={`${plainPct(t.predicted_win_rate)} · ${t.n_matches ?? '—'} matches`} />
      <KV k="Regime at entry" v={t.entry_regime ?? '—'} />
      {t.broker_order_id ? <KV k="Kite order" v={`${t.broker_order_id}${t.broker_exit_order_id ? ` → ${t.broker_exit_order_id}` : ''}`} /> : null}

      <div className="panel-title mb-1 mt-4">Journal</div>
      <div className="mb-2 flex flex-wrap gap-1.5">
        {[...new Set([...QUICK_TAGS, ...tags])].map((tag) => (
          <button
            key={tag}
            type="button"
            onClick={() => toggle(tag)}
            className={`rounded-[2px] px-1.5 py-0.5 font-mono text-[10px] ${tags.includes(tag) ? 'bg-primary text-primary-foreground' : 'border border-border text-muted-foreground'}`}
          >
            {tag}
          </button>
        ))}
      </div>
      <textarea
        value={note}
        onChange={(e) => setNote(e.target.value)}
        rows={6}
        maxLength={4000}
        placeholder="What happened? Would you take this trade again?"
        className="mb-2 w-full border border-input bg-background p-2 text-[16px] outline-none focus:border-primary md:text-[12px]"
      />
      <Button onClick={save} disabled={busy} className="w-full">
        Save journal
      </Button>
    </SideSheet>
  )
}

export function TradesPage() {
  const [scope, setScope] = useState<Scope>('prod')
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [outcome, setOutcome] = useState('')
  const [ticker, setTicker] = useState('')
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<Trade | null>(null)
  const query = qs({ scope, from, to, outcome, ticker, limit: PAGE_SIZE, offset })
  const { data, error, reload } = usePoll<{ total: number; trades: Trade[] }>(`/api/trades${query}`, 120_000)

  useEffect(() => setOffset(0), [scope, from, to, outcome, ticker])

  const cols: DataTableColumn<Trade>[] = [
    {
      key: 'sym',
      header: 'Stock',
      mobileTitle: true,
      render: (t) => (
        <span className="flex items-center gap-2">
          <span className="font-mono font-semibold">{symbol(t.ticker)}</span>
          <StatusTag status={t.status} />
          {t.journal?.note || t.journal?.tags.length ? <span title="Has journal note">📝</span> : null}
        </span>
      ),
    },
    { key: 'in', header: 'Entry', render: (t) => `${istDate(t.entry_date)}${t.entry_scan_time ? ` ${t.entry_scan_time}` : ''}` },
    { key: 'hz', header: 'Hz', mobileHide: true, render: (t) => t.horizon_label },
    { key: 'pat', header: 'Pattern', mobileHide: true, render: (t) => <span className="text-[11px]">{humanize(t.patterns)}</span> },
    { key: 'sec', header: 'Sector', mobileHide: true, render: (t) => <span className="text-[11px]">{t.sector ?? '—'}</span> },
    { key: 'ep', header: 'Entry ₹', numeric: true, render: (t) => num(t.entry_price) },
    { key: 'xp', header: 'Exit ₹', numeric: true, render: (t) => num(t.exit_price) },
    { key: 'why', header: 'Exit reason', mobileHide: true, render: (t) => <span className="text-[11px]">{humanize(t.exit_reason)}</span> },
    { key: 'ret', header: 'Net %', numeric: true, render: (t) => pct(t.actual_return_pct) },
    { key: 'pnl', header: 'Net ₹', numeric: true, render: (t) => <Pnl value={t.net_pnl_rs ?? null} /> },
    { key: 'mode', header: 'Mode', render: (t) => <ModeTag mode={t.exec_mode} /> },
  ]

  const total = data?.total ?? 0
  const exportUrl = `/api/export.xlsx${qs({ from, to })}`

  return (
    <Page
      title="Trades & Journal"
      actions={
        <a href={exportUrl} download>
          <Button size="sm" variant="outline">
            <Download className="size-4" /> Excel
          </Button>
        </a>
      }
    >
      <ErrorLine error={error} />
      <div className="grid grid-cols-2 items-end gap-2 sm:flex sm:flex-wrap [&_input]:min-w-0 [&_select]:min-w-0">
        <Field label="Scope">
          <select className={inputClass} value={scope} onChange={(e) => setScope(e.target.value as Scope)}>
            {SCOPES.map((s) => (
              <option key={s.id} value={s.id}>
                {s.label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Outcome">
          <select className={inputClass} value={outcome} onChange={(e) => setOutcome(e.target.value)}>
            <option value="">Any</option>
            <option value="won">Won</option>
            <option value="lost">Lost</option>
            <option value="open">Open</option>
            <option value="manual">Manual exit</option>
          </select>
        </Field>
        <Field label="From (entry)">
          <input type="date" className={inputClass} value={from} onChange={(e) => setFrom(e.target.value)} />
        </Field>
        <Field label="To (entry)">
          <input type="date" className={inputClass} value={to} onChange={(e) => setTo(e.target.value)} />
        </Field>
        <Field label="Stock">
          <input className={`${inputClass} sm:w-28`} value={ticker} placeholder="e.g. TCS" onChange={(e) => setTicker(e.target.value.trim())} />
        </Field>
      </div>
      <Panel title={`${total} trades`} className="shrink-0">
        <DataTable columns={cols} rows={data?.trades ?? []} rowKey={(t) => t.id} onRowClick={setSelected} selectedKey={selected?.id} emptyMessage="No trades match these filters" />
      </Panel>
      {total > PAGE_SIZE ? (
        <div className="flex items-center justify-center gap-3 text-[12px]">
          <Button size="sm" variant="outline" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
            ← Newer
          </Button>
          <span className="num">
            {offset + 1}–{Math.min(offset + PAGE_SIZE, total)} of {total}
          </span>
          <Button size="sm" variant="outline" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)}>
            Older →
          </Button>
        </div>
      ) : null}
      <p className="text-[11px] text-muted-foreground">
        Excel export (for the chosen dates, all scopes): trades with charges and net ₹, shadow trades, signal log, daily P&L, and breakdowns by
        pattern, sector, horizon, scan time, month and mode.
      </p>
      {selected ? (
        <TradeSheet
          t={selected}
          onClose={() => setSelected(null)}
          onSaved={() => {
            void reload()
            setSelected(null)
          }}
        />
      ) : null}
    </Page>
  )
}
