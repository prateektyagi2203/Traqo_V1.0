import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

import { Dot, LIGHT_ORDER, lightTone, lightWord } from '@/components/shell/StatusBar'
import { RunMissedBar } from '@/components/shell/RunMissed'
import { SessionBar } from '@/components/shell/SessionControl'
import { SlotClockBanner } from '@/components/shell/SlotClockBanner'
import { DataTable, type DataTableColumn } from '@/components/ui/data-table'
import { Meter, Pnl, Stat, toneOf } from '@/components/ui/kit'
import { Empty, Page, StatusTag } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import type { GateView, PerformanceView, PositionsView, TodayView, Trade } from '@/lib/api'
import { useApp } from '@/lib/app-context'
import { axisTick, chartColors as c } from '@/lib/colors'
import { inr, istDate, num, pct, plainPct, symbol } from '@/lib/format'
import { usePoll } from '@/lib/poll'
import { navigate } from '@/lib/router'

export const VERDICT_TONE = { PASS: 'profit', FAIL: 'loss', IN_PROGRESS: 'warn', NO_DATA: 'muted' } as const

export function EquityChart({ perf, height = 'h-64' }: { perf: PerformanceView | null; height?: string }) {
  const data = (perf?.daily ?? []).map((d) => ({ ...d, label: istDate(d.exit_date) }))
  return (
    <Panel title="Equity curve · net ₹ after charges" className={height}>
      {data.length === 0 ? (
        <Empty>No closed production trades yet</Empty>
      ) : (
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={data} margin={{ top: 10, right: 16, left: 4, bottom: 0 }}>
            <CartesianGrid strokeDasharray="3 3" stroke={c.border} />
            <XAxis dataKey="label" tick={axisTick} minTickGap={24} />
            <YAxis tick={axisTick} tickFormatter={(v: number) => inr(v)} width={72} />
            <Tooltip formatter={(v) => inr(Number(v))} />
            <Line type="monotone" dataKey="cumulative_pnl_rs" name="Cumulative" stroke={c.primary} dot={data.length < 30} strokeWidth={2} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      )}
    </Panel>
  )
}

export function DashboardPage() {
  const { status } = useApp()
  const perf = usePoll<PerformanceView>('/api/performance?scope=prod', 60_000)
  const gate = usePoll<GateView>('/api/gate', 60_000)
  const today = usePoll<TodayView>('/api/today', 30_000)
  const pos = usePoll<PositionsView>('/api/positions', 30_000)
  const recent = usePoll<{ trades: Trade[] }>('/api/trades?scope=prod&limit=8', 60_000)
  const s = perf.data?.stats
  const g = gate.data
  const t = today.data
  const p = pos.data

  const cols: DataTableColumn<Trade>[] = [
    { key: 'sym', header: 'Stock', mobileTitle: true, render: (r) => <span className="font-mono font-semibold">{symbol(r.ticker)}</span> },
    { key: 'st', header: 'Status', render: (r) => <StatusTag status={r.status} /> },
    { key: 'in', header: 'Entry', render: (r) => istDate(r.entry_date) },
    { key: 'ret', header: 'Net %', numeric: true, render: (r) => (r.status === 'OPEN' ? '—' : pct(r.actual_return_pct)) },
    { key: 'pnl', header: 'Net ₹', numeric: true, render: (r) => <Pnl value={r.net_pnl_rs ?? null} /> },
  ]

  const gateTrades = g?.criteria.find((x) => x.key === 'trades')

  return (
    <Page title="Dashboard">
      {t?.trading_day ? <SlotClockBanner clock={t.slot_clock} reload={today.reload} /> : null}
      <SessionBar reload={today.reload} />
      {t?.trading_day ? <RunMissedBar info={t.catch_up} reload={today.reload} /> : null}
      <div className="grid shrink-0 grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        <Stat label="Net P&L (prod)" value={<Pnl value={s?.net_pnl_rs ?? 0} />} tone={toneOf(s?.net_pnl_rs)} sub={`${s?.trades ?? 0} closed · excl. manual exits`} />
        <Stat label="Win rate" value={plainPct(s?.win_rate)} sub={`${s?.wins ?? 0}W / ${s?.losses ?? 0}L`} />
        <Stat label="Profit factor" value={num(s?.profit_factor)} sub="Σ net wins ÷ Σ net losses (%)" />
        <Stat label="Today realised" value={<Pnl value={t?.realised_pnl_rs ?? 0} />} tone={toneOf(t?.realised_pnl_rs)} sub={`${t?.exits.length ?? 0} exits · ${t?.entries.length ?? 0} entries`} />
        <Stat
          label="Open positions"
          value={p?.positions.length ?? 0}
          sub={
            <span>
              unrealised <Pnl value={p?.unrealised_rs ?? 0} /> · deployed {inr(p?.deployed_rs ?? 0)}
            </span>
          }
        />
        <Stat
          label="Go-live gate"
          value={<Tag tone={g ? VERDICT_TONE[g.verdict] : 'muted'}>{g?.verdict.replace('_', ' ') ?? '—'}</Tag>}
          sub={gateTrades ? `${gateTrades.value ?? 0}/${gateTrades.target} trades · day ${g?.days_elapsed ?? 0}` : 'no window yet'}
        />
      </div>

      <div className="grid shrink-0 grid-cols-1 gap-2 lg:grid-cols-3">
        <div className="lg:col-span-2">
          <EquityChart perf={perf.data} />
        </div>
        <Panel title="System health" headerRight={<Tag tone={status?.all_ok ? 'profit' : 'loss'}>{status?.all_ok ? 'ALL OK' : 'ATTENTION'}</Tag>} className="h-64">
          <div className="flex flex-col">
            {LIGHT_ORDER.map(({ key }) => {
              const light = status?.lights[key]
              return (
                <button
                  key={key}
                  type="button"
                  onClick={() => navigate(key === 'bot' ? '/today' : '/settings')}
                  className="flex items-start gap-2 border-b border-border/50 px-3 py-2 text-left hover:bg-accent"
                >
                  <Dot tone={lightTone(light?.state)} className="mt-1" />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center justify-between gap-2 text-[12px] font-medium">
                      <span>{light?.label ?? key}</span>
                      <span className="num text-[10px] text-muted-foreground">{lightWord(key, light?.state)}</span>
                    </div>
                    <div className="truncate text-[11px] text-muted-foreground">{light?.detail ?? '—'}</div>
                  </div>
                </button>
              )
            })}
          </div>
        </Panel>
      </div>

      <div className="grid shrink-0 grid-cols-1 gap-2 lg:grid-cols-3">
        <Panel title="Today" headerRight={<button type="button" className="text-[11px] text-primary" onClick={() => navigate('/today')}>open →</button>}>
          <div className="p-3">
            {!t?.trading_day ? (
              <div className="text-[12px] text-muted-foreground">No market today ({t?.phase ?? '—'}).</div>
            ) : (
              <>
                <div className="mb-1 flex justify-between text-[12px]">
                  <span>{t.uncapped ? 'Entries today' : 'Entries used'}</span>
                  <span className="num">{t.uncapped ? t.used : `${t.used} / ${t.cap}`}</span>
                </div>
                {!t.uncapped && <Meter value={t.used} max={t.cap} tone="info" />}
                <div className="mt-3 flex flex-wrap gap-1.5">
                  {t.slots.map((sl) => (
                    <Tag key={sl.slot} tone={sl.state === 'done' ? 'profit' : ['failed', 'missed', 'data_unavailable'].includes(sl.state) ? 'loss' : sl.state === 'due' || sl.state === 'stopped' ? 'warn' : 'muted'}>
                      {sl.slot} {sl.state.replace('_', ' ')}
                    </Tag>
                  ))}
                </div>
              </>
            )}
          </div>
        </Panel>
        <Panel title="Recent production trades" className="lg:col-span-2" headerRight={<button type="button" className="text-[11px] text-primary" onClick={() => navigate('/trades')}>all →</button>}>
          <DataTable columns={cols} rows={recent.data?.trades ?? []} rowKey={(r) => r.id} emptyMessage="No production trades yet — the first BTST entries will appear here" />
        </Panel>
      </div>
    </Page>
  )
}
