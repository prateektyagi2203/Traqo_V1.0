import { CheckCircle2, Circle, XCircle } from 'lucide-react'

import { Meter, Pnl, Stat, toneOf } from '@/components/ui/kit'
import { ErrorLine, Page } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import type { GateCriterion, GateView } from '@/lib/api'
import { num, plainPct } from '@/lib/format'
import { usePoll } from '@/lib/poll'
import { VERDICT_TONE } from '@/pages/DashboardPage'

const VERDICT_TEXT: Record<GateView['verdict'], string> = {
  NO_DATA: 'The paper phase starts with the first scheduled run. Nothing to judge yet.',
  IN_PROGRESS: 'Collecting evidence. Keep the bot running untouched until the trade and day minimums are met.',
  FAIL: 'Do not go live. Review the failing criteria, fix the cause, and restart the paper window.',
  PASS: 'All criteria met. Review the trades once more, then switch EXECUTION_MODE=LIVE with Kite logged in.',
}

// For these criteria a lower value is better and the target is a ceiling.
const CEILING = new Set(['kill_switch', 'infra', 'drawdown'])

function CriterionRow({ c }: { c: GateCriterion }) {
  const ceiling = CEILING.has(c.key)
  const Icon = c.pass ? CheckCircle2 : ceiling || c.key === 'pf' ? XCircle : Circle
  const color = c.pass ? 'text-profit' : ceiling || c.key === 'pf' ? 'text-loss' : 'text-muted-foreground'
  const value = c.value === null ? '—' : c.key === 'pf' ? num(c.value) : c.key === 'drawdown' ? `${num(c.value)}%` : String(c.value)
  return (
    <div className="border-b border-border/50 px-3 py-2.5">
      <div className="flex items-center gap-2">
        <Icon className={`size-4 shrink-0 ${color}`} />
        <span className="flex-1 text-[12px] font-medium">{c.label}</span>
        <span className="num text-[12px]">
          {value} <span className="text-muted-foreground">/ {c.key === 'pf' ? num(c.target) : c.target}</span>
        </span>
      </div>
      {!ceiling && c.value !== null ? (
        <div className="mt-1.5 pl-6">
          <Meter value={c.value} max={c.target} tone={c.pass ? 'profit' : 'info'} />
        </div>
      ) : null}
      {c.details?.length ? (
        <ul className="mt-1 max-h-28 overflow-auto pl-6 text-[11px] text-muted-foreground">
          {c.details.map((d) => (
            <li key={d}>{d}</li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}

export function GatePage() {
  const { data, error } = usePoll<GateView>('/api/gate', 120_000)
  const g = data
  const s = g?.stats
  return (
    <Page title="Go-Live Gate">
      <ErrorLine error={error} />
      <Panel title="Verdict">
        <div className="flex flex-col gap-2 p-3 sm:flex-row sm:items-center">
          <Tag tone={g ? VERDICT_TONE[g.verdict] : 'muted'} className="self-start px-3 py-1 text-[13px]">
            {g?.verdict.replace('_', ' ') ?? '—'}
          </Tag>
          <div className="text-[12px] text-muted-foreground">
            {g ? VERDICT_TEXT[g.verdict] : 'Loading…'}
            {g?.window_start ? (
              <div className="mt-0.5">
                Paper window from <b className="num">{g.window_start}</b> · {g.days_elapsed} trading days · currently in <b>{g.mode}</b> mode
              </div>
            ) : null}
          </div>
        </div>
      </Panel>
      <div className="grid shrink-0 grid-cols-2 gap-2 md:grid-cols-4">
        <Stat label="Paper trades" value={s?.trades ?? 0} sub={`${s?.wins ?? 0}W / ${s?.losses ?? 0}L`} />
        <Stat label="Win rate" value={plainPct(s?.win_rate)} />
        <Stat label="Net P&L" value={<Pnl value={s?.net_pnl_rs ?? 0} />} tone={toneOf(s?.net_pnl_rs)} />
        <Stat label={`Rolling PF (last ${g?.rolling_n ?? '—'})`} value={num(g?.rolling_pf)} sub="kill-switch input" />
      </div>
      <Panel title="Criteria" className="shrink-0">
        {(g?.criteria ?? []).map((c) => (
          <CriterionRow key={c.key} c={c} />
        ))}
      </Panel>
      <p className="text-[11px] text-muted-foreground">
        Manual exits are excluded from the gate. A tripped kill-switch, or a profit factor below target once the trade minimum is reached, fails the gate
        immediately.
      </p>
    </Page>
  )
}
