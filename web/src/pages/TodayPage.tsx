import { RunMissedBar, RunMissedButton } from '@/components/shell/RunMissed'
import { DataTable, type DataTableColumn } from '@/components/ui/data-table'
import { Meter, Pnl, Stat, toneOf } from '@/components/ui/kit'
import { Empty, ErrorLine, Page, StatusTag } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import type { CatchUp, SlotRow, SlotState, TodayView, Trade } from '@/lib/api'
import { humanize, istHm, num, pct, symbol } from '@/lib/format'
import { usePoll } from '@/lib/poll'
import { cn } from '@/lib/utils'

const STATE_TONE: Record<SlotState, 'profit' | 'loss' | 'warn' | 'muted' | 'info'> = {
  done: 'profit',
  failed: 'loss',
  data_unavailable: 'loss',
  missed: 'loss',
  due: 'warn',
  running: 'info',
  pending: 'muted',
  off: 'muted',
  stopped: 'warn',
}

const STATE_HELP: Partial<Record<SlotState, string>> = {
  stopped: 'Session was stopped manually, so this slot did not run. Press Start session on the Dashboard to resume.',
  data_unavailable: 'FYERS data was unavailable, so the slot was skipped (fail-closed, no Yahoo fallback).',
  missed: 'The slot time passed without a run. Check the server cron and FYERS login.',
  failed: 'The run crashed. See Alerts → Engine log.',
  due: 'Scheduled time has passed; the run should start within a minute.',
}

function SlotCard({ s, catchUp, reload, uncapped }: { s: SlotRow; catchUp: CatchUp | null | undefined; reload: () => void; uncapped?: boolean }) {
  const counts = Object.entries(s.signals)
  const showRun = !!catchUp && catchUp.slot === s.slot && ['missed', 'failed', 'data_unavailable'].includes(s.state)
  return (
    <div className={cn('border border-border bg-panel p-3', s.state === 'due' && 'border-warn')}>
      <div className="mb-1 flex items-center justify-between gap-2">
        <div className="flex items-baseline gap-2">
          <span className="num text-[15px] font-semibold">{s.slot}</span>
          <span className="text-[11px] text-muted-foreground">{s.kind === 'monitor' ? 'exit monitor' : uncapped ? 'scan' : `scan · budget ${s.budget}${s.core_only ? ' · core only' : ''}`}</span>
        </div>
        <Tag tone={STATE_TONE[s.state] ?? 'muted'}>{s.state.replace('_', ' ')}</Tag>
      </div>
      {STATE_HELP[s.state] ? <div className="mb-1 text-[11px] text-muted-foreground">{STATE_HELP[s.state]}</div> : null}
      {s.kind === 'scan' && (counts.length > 0 || s.entered > 0) ? (
        <div className="flex flex-wrap gap-1.5 text-[11px]">
          <Tag tone="profit">entered {s.entered}</Tag>
          {counts.map(([k, v]) => (
            <Tag key={k} tone={k === 'taken' ? 'profit' : k === 'order_failed' ? 'loss' : 'muted'}>
              {humanize(k)} {v}
            </Tag>
          ))}
        </div>
      ) : null}
      {s.runs.length > 0 ? (
        <div className="mt-1 text-[10px] text-muted-foreground">
          {s.runs.map((r, i) => (
            <span key={i} className="mr-2 num">
              {istHm(r.started_at)}→{r.finished_at ? istHm(r.finished_at) : '…'} {r.status}
            </span>
          ))}
        </div>
      ) : null}
      {showRun ? (
        <div className="mt-2">
          <RunMissedButton info={catchUp} reload={reload} size="sm" />
        </div>
      ) : null}
    </div>
  )
}

const tradeCols = (exits: boolean): DataTableColumn<Trade>[] => [
  { key: 'sym', header: 'Stock', mobileTitle: true, render: (r) => <span className="font-mono font-semibold">{symbol(r.ticker)}</span> },
  { key: 'slot', header: 'Slot', render: (r) => r.entry_scan_time ?? '—' },
  { key: 'pat', header: 'Pattern', mobileHide: true, render: (r) => <span className="text-[11px]">{humanize(r.patterns)}</span> },
  { key: 'in', header: 'Entry ₹', numeric: true, render: (r) => num(r.entry_price) },
  ...(exits
    ? [
        { key: 'out', header: 'Exit ₹', numeric: true, render: (r: Trade) => num(r.exit_price) },
        { key: 'st', header: 'Result', render: (r: Trade) => <StatusTag status={r.status} /> },
        { key: 'ret', header: 'Net %', numeric: true, render: (r: Trade) => pct(r.actual_return_pct) },
        { key: 'pnl', header: 'Net ₹', numeric: true, render: (r: Trade) => <Pnl value={r.net_pnl_rs ?? null} /> },
      ]
    : [
        { key: 'tgt', header: 'Target', numeric: true, render: (r: Trade) => num(r.target_price) },
        { key: 'sl', header: 'Stop', numeric: true, render: (r: Trade) => num(r.sl_price) },
        { key: 'qty', header: 'Qty', numeric: true, render: (r: Trade) => r.quantity ?? '—' },
      ]),
]

export function TodayPage() {
  const { data, error, reload } = usePoll<TodayView>('/api/today', 30_000)
  const t = data
  return (
    <Page title={`Today${t ? ` · ${t.date}` : ''}`}>
      <ErrorLine error={error} />
      {t?.trading_day ? <RunMissedBar info={t.catch_up} reload={reload} /> : null}
      <div className="grid shrink-0 grid-cols-2 gap-2 md:grid-cols-4">
        <Stat
          label={t?.uncapped ? 'Entries today' : 'Entries used'}
          value={t?.uncapped ? `${t?.used ?? 0}` : `${t?.used ?? 0} / ${t?.cap ?? 0}`}
          sub={t?.uncapped ? 'all qualifying signals' : <Meter value={t?.used ?? 0} max={t?.cap ?? 1} tone="info" />}
        />
        <Stat label="Realised today" value={<Pnl value={t?.realised_pnl_rs ?? 0} />} tone={toneOf(t?.realised_pnl_rs)} sub={`${t?.exits.length ?? 0} exits`} />
        <Stat label="Open positions" value={t?.open_positions ?? 0} sub="carried overnight (BTST)" />
        <Stat label="Entry cut-off" value={t?.cutoff ?? '—'} sub="no new entries after this" />
      </div>
      {t && !t.trading_day ? (
        <Panel title="Schedule">
          <Empty>No market today ({t.phase.replace('_', ' ').toLowerCase()}). Slots run Monday–Friday on NSE trading days.</Empty>
        </Panel>
      ) : (
        <div className="grid shrink-0 grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-5">
          {(t?.slots ?? []).map((s) => (
            <SlotCard key={s.slot} s={s} catchUp={t?.catch_up} reload={reload} uncapped={t?.uncapped} />
          ))}
        </div>
      )}
      <Panel title={`Entries today (${t?.entries.length ?? 0})`} className="shrink-0">
        <DataTable columns={tradeCols(false)} rows={t?.entries ?? []} rowKey={(r) => r.id} emptyMessage="No entries yet today" />
      </Panel>
      <Panel title={`Exits today (${t?.exits.length ?? 0})`} className="shrink-0">
        <DataTable columns={tradeCols(true)} rows={t?.exits ?? []} rowKey={(r) => r.id} emptyMessage="No exits yet today" />
      </Panel>
    </Page>
  )
}
