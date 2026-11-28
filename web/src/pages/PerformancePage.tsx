import { useMemo, useState } from 'react'
import { Area, AreaChart, Bar, BarChart, CartesianGrid, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'

import { DataTable, type DataTableColumn } from '@/components/ui/data-table'
import { Chip, Pnl, Stat, toneOf } from '@/components/ui/kit'
import { Empty, ErrorLine, Field, KV, Page, inputClass } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import { qs, type GroupRow, type PerformanceView, type Scope, type Stats } from '@/lib/api'
import { axisTick, chartColors as c } from '@/lib/colors'
import { humanize, inr, istDate, num, pct, plainPct } from '@/lib/format'
import { usePoll } from '@/lib/poll'
import { EquityChart } from '@/pages/DashboardPage'

const BREAKDOWNS = [
  { key: 'by_pattern', label: 'Pattern' },
  { key: 'by_sector', label: 'Sector' },
  { key: 'by_scan_time', label: 'Scan slot' },
  { key: 'by_horizon', label: 'Horizon' },
  { key: 'by_exit_reason', label: 'Exit reason' },
  { key: 'by_weekday', label: 'Weekday' },
  { key: 'by_month', label: 'Month' },
  { key: 'by_mode', label: 'Mode' },
] as const
type BreakdownKey = (typeof BREAKDOWNS)[number]['key']

const groupCols: DataTableColumn<GroupRow>[] = [
  { key: 'g', header: 'Group', mobileTitle: true, render: (g) => <span className="font-mono font-semibold">{humanize(g.group)}</span> },
  { key: 't', header: 'Trades', numeric: true, render: (g) => g.trades },
  { key: 'w', header: 'Win %', numeric: true, render: (g) => plainPct(g.win_rate_pct) },
  { key: 'pf', header: 'PF', numeric: true, render: (g) => num(g.profit_factor) },
  { key: 'a', header: 'Avg net %', numeric: true, render: (g) => pct(g.avg_return_pct) },
  { key: 'n', header: 'Net ₹', numeric: true, render: (g) => <Pnl value={g.net_pnl_rs} /> },
]

function StatsBlock({ title, s }: { title: string; s: Stats | undefined }) {
  return (
    <Panel title={title}>
      <div className="px-3 py-1">
        <KV k="Trades" v={`${s?.trades ?? 0} (${s?.wins ?? 0}W / ${s?.losses ?? 0}L)`} />
        <KV k="Win rate" v={plainPct(s?.win_rate)} />
        <KV k="Profit factor" v={num(s?.profit_factor)} />
        <KV k="Avg win / loss" v={`${pct(s?.avg_win_pct)} / ${pct(s?.avg_loss_pct)}`} />
        <KV k="Net ₹" v={<Pnl value={s?.net_pnl_rs ?? 0} />} />
      </div>
    </Panel>
  )
}

export function PerformancePage() {
  const [scope, setScope] = useState<Scope>('prod')
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [tab, setTab] = useState<BreakdownKey>('by_pattern')
  const { data, error } = usePoll<PerformanceView>(`/api/performance${qs({ scope, from, to })}`, 120_000)
  const s = data?.stats

  const ddData = useMemo(() => {
    let peak = 0
    return (data?.daily ?? []).map((d) => {
      peak = Math.max(peak, d.cumulative_pnl_rs)
      return { label: istDate(d.exit_date), drawdown: d.cumulative_pnl_rs - peak }
    })
  }, [data])
  const daily = (data?.daily ?? []).map((d) => ({ ...d, label: istDate(d.exit_date) }))
  const groups = data ? (data[tab] as GroupRow[]) : []

  return (
    <Page
      title="Performance"
      actions={
        <div className="grid w-full grid-cols-3 gap-2 sm:flex sm:w-auto [&_input]:min-w-0 [&_select]:min-w-0">
          <Field label="Scope">
            <select className={inputClass} value={scope} onChange={(e) => setScope(e.target.value as Scope)}>
              <option value="prod">Production</option>
              <option value="paper">Paper</option>
              <option value="live">Live</option>
              <option value="legacy">Legacy</option>
              <option value="all">All</option>
            </select>
          </Field>
          <Field label="From (exit)">
            <input type="date" className={inputClass} value={from} onChange={(e) => setFrom(e.target.value)} />
          </Field>
          <Field label="To (exit)">
            <input type="date" className={inputClass} value={to} onChange={(e) => setTo(e.target.value)} />
          </Field>
        </div>
      }
    >
      <ErrorLine error={error} />
      <div className="grid shrink-0 grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        <Stat label="Net P&L" value={<Pnl value={s?.net_pnl_rs ?? 0} />} tone={toneOf(s?.net_pnl_rs)} sub={`${s?.trades ?? 0} closed · excl. manual exits`} />
        <Stat label="Win rate" value={plainPct(s?.win_rate)} sub={`${s?.wins ?? 0}W / ${s?.losses ?? 0}L`} />
        <Stat label="Profit factor" value={num(s?.profit_factor)} sub="Σ net wins ÷ Σ net losses (%)" />
        <Stat label="Avg trade (net)" value={pct(s?.avg_return_pct)} sub={`win ${pct(s?.avg_win_pct)} · loss ${pct(s?.avg_loss_pct)}`} />
        <Stat label="Best / worst" value={<span className="text-base"><Pnl value={s?.best_rs} /> / <Pnl value={s?.worst_rs} /></span>} />
        <Stat label="Max drawdown" value={inr(-(s?.max_drawdown_rs ?? 0))} tone={(s?.max_drawdown_rs ?? 0) > 0 ? 'loss' : 'default'} sub={`${num(s?.max_drawdown_pct)}% of capital`} />
      </div>

      <div className="grid shrink-0 grid-cols-1 gap-2 lg:grid-cols-3">
        <div className="lg:col-span-2">
          <EquityChart perf={data} height="h-72" />
        </div>
        <Panel title="Drawdown from peak (₹)" className="h-72">
          {ddData.length === 0 ? (
            <Empty>No closed trades yet</Empty>
          ) : (
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={ddData} margin={{ top: 10, right: 16, left: 4, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke={c.border} />
                <XAxis dataKey="label" tick={axisTick} minTickGap={24} />
                <YAxis tick={axisTick} tickFormatter={(v: number) => inr(v)} width={72} />
                <Tooltip formatter={(v) => inr(Number(v))} />
                <Area type="monotone" dataKey="drawdown" stroke={c.loss} fill={c.loss} fillOpacity={0.2} isAnimationActive={false} />
              </AreaChart>
            </ResponsiveContainer>
          )}
        </Panel>
      </div>

      <Panel title="Daily net P&L (by exit date)" className="h-56 shrink-0">
        {daily.length === 0 ? (
          <Empty>No closed trades yet</Empty>
        ) : (
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={daily} margin={{ top: 10, right: 16, left: 4, bottom: 0 }}>
              <CartesianGrid strokeDasharray="3 3" stroke={c.border} />
              <XAxis dataKey="label" tick={axisTick} minTickGap={16} />
              <YAxis tick={axisTick} tickFormatter={(v: number) => inr(v)} width={72} />
              <Tooltip formatter={(v) => inr(Number(v))} />
              <Bar dataKey="net_pnl_rs" name="Net" isAnimationActive={false}>
                {daily.map((d) => (
                  <Cell key={d.exit_date} fill={d.net_pnl_rs >= 0 ? c.profit : c.loss} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        )}
      </Panel>

      <Panel
        title="Breakdown"
        className="shrink-0"
        headerRight={
          <div className="flex flex-wrap gap-1">
            {BREAKDOWNS.map((b) => (
              <Chip key={b.key} active={tab === b.key} onClick={() => setTab(b.key)}>
                {b.label}
              </Chip>
            ))}
          </div>
        }
      >
        <DataTable columns={groupCols} rows={groups} rowKey={(g) => g.group} emptyMessage="No closed trades in this scope" />
      </Panel>

      <div className="grid shrink-0 grid-cols-1 gap-2 md:grid-cols-3">
        <StatsBlock title="Manual exits (reported separately)" s={data?.manual_exits} />
        <StatsBlock title="Including manual exits" s={data?.stats_incl_manual} />
        <Panel title="Shadow book (signals we did not take)">
          <div className="px-3 py-1">
            <KV k="All shadow · trades" v={data?.shadow.all.trades ?? 0} />
            <KV k="All shadow · win % / PF" v={`${plainPct(data?.shadow.all.win_rate)} / ${num(data?.shadow.all.profit_factor)}`} />
            <KV k="BTST shadow · trades" v={data?.shadow.prod_horizons.trades ?? 0} />
            <KV k="BTST shadow · win % / PF" v={`${plainPct(data?.shadow.prod_horizons.win_rate)} / ${num(data?.shadow.prod_horizons.profit_factor)}`} />
            <p className="py-1.5 text-[10px] text-muted-foreground">If the shadow book beats production for weeks, the filters are too strict.</p>
          </div>
        </Panel>
      </div>
    </Page>
  )
}
