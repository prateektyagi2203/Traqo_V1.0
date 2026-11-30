import type { ReactNode } from 'react'

import { Page } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import type { SettingsView } from '@/lib/api'
import { humanize, inr } from '@/lib/format'
import { usePoll } from '@/lib/poll'

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Panel title={title} className="shrink-0">
      <div className="space-y-1.5 p-3 text-[12px] leading-relaxed [&_b]:font-semibold [&_li]:ml-4 [&_li]:list-disc">{children}</div>
    </Panel>
  )
}

export function HelpPage() {
  const { data: s } = usePoll<SettingsView>('/api/settings', 300_000)
  const slots = s ? Object.keys(s.schedule.slots).join(', ') : '—'
  return (
    <Page title="Help">
      <div className="grid grid-cols-1 gap-2 lg:grid-cols-2">
        <Section title="The strategy — BTST Core">
          <p>
            Buy a stock in the afternoon on a qualifying candlestick signal and sell it on the next trading day ({s?.strategy.horizons.join(', ') ?? '1d'}). Only
            signals with confidence <b>{s?.strategy.min_confidence ?? '—'}</b> or better pass the production gate.
          </p>
          <ul>
            <li>
              Core patterns: {s ? s.strategy.core_patterns.map(humanize).join(', ') : '—'}.{' '}
              {s?.sizing.uncapped ? 'Core patterns get the larger size; other qualifying patterns are also accepted at every scan.' : `Before ${s?.schedule.core_only_before ?? '—'} only these are accepted.`}
            </li>
            <li>Blocked patterns and sectors are never traded, however strong the signal.</li>
            <li>
              Size: {s ? `${inr(s.sizing.core)} per core trade, ${inr(s.sizing.reduced)} reduced, ${inr(s.sizing.ramp)} for the first ${s.sizing.ramp_trades} trades` : '—'}.{' '}
              {s?.sizing.uncapped ? 'Every qualifying signal is entered, with no daily limit (max 4 open per sector).' : `At most ${s?.sizing.max_trades_per_day ?? '—'} entries a day.`}
            </li>
            <li>All returns and P&L in the app are <b>net of brokerage, STT, stamp duty and exchange charges</b>.</li>
          </ul>
        </Section>

        <Section title="What runs automatically">
          <ul>
            <li>
              <b>{s?.schedule.monitor ?? '—'}</b> — exit monitor: sells yesterday&apos;s positions; a gap-down of {s?.schedule.gap_exit_pct ?? '—'}% or more below entry
              exits at the open.
            </li>
            <li>
              <b>Scan slots {slots}</b> —{' '}
              {s?.sizing.uncapped ? 'each slot enters every qualifying signal.' : 'each slot may take up to its budget of new entries; unused budget rolls forward.'} No entries after{' '}
              {s?.schedule.entry_cutoff ?? '—'}.
            </li>
            <li>A slot with no successful run 15 minutes after its time shows as “missed” on the Today page; failed scans raise a notification.</li>
            <li>Market data comes only from FYERS. If FYERS is down, the slot is marked “data unavailable” and nothing is bought (fail closed).</li>
          </ul>
        </Section>

        <Section title="Your daily routine">
          <ol className="ml-4 list-decimal space-y-1">
            <li>Before 09:15 — open the app, check the FYERS light. If it is red, Settings → FYERS → Log in.</li>
            <li>LIVE mode only — also log in to Kite (the token expires every day).</li>
            <li>During the day — nothing. Watch notifications for entries, exits and problems.</li>
            <li>Evening — read the daily summary; add journal notes to any trade that surprised you.</li>
            <li>Weekly — check Performance and the Go-Live Gate; download the Excel for deeper analysis.</li>
          </ol>
        </Section>

        <Section title="Status lights">
          <ul>
            <li>
              <b>Server</b> — the app reached the server.
            </li>
            <li>
              <b>FYERS</b> — green when today&apos;s data token works. Red means log in again.
            </li>
            <li>
              <b>Kite</b> — grey (off) in PAPER mode; must be green before LIVE scans.
            </li>
            <li>
              <b>Bot</b> — green when the latest scheduled slot ran; red when a slot failed or was missed.
            </li>
            <li>
              <b>Exits</b> — green (LIVE) while the 60-second exit watcher is running. It checks the price of every open position each minute and
              sells at that price the moment the stop-loss or target is hit. Red means it stopped or the price feed failed — positions are then only
              checked at the scheduled runs.
            </li>
            <li>
              <b>Kill-switch</b> — red when entries are blocked: rolling profit factor below {s?.kill_switch.min_pf ?? '—'} over the last{' '}
              {s?.kill_switch.rolling_n ?? '—'} trades, drawdown beyond {s?.kill_switch.max_dd_pct ?? '—'}%, or a manual stop.
            </li>
          </ul>
        </Section>

        <Section title="Stop button and manual exits">
          <p>
            <b>STOP ENTRIES</b> (or Settings → Kill-switch) blocks new buys immediately. Open positions still exit on schedule. Turning it back on in LIVE
            mode needs your app password.
          </p>
          <p>
            <b>Manual exit</b> on the Positions page sells at the current FYERS price (a Kite market order in LIVE). Manual exits are kept out of the
            strategy statistics and the go-live gate so they cannot flatter or hurt the record.
          </p>
        </Section>

        <Section title="Paper → live">
          <p>
            The bot trades on paper first. The Go-Live Gate turns PASS after at least {s?.gate.min_trades ?? '—'} trades over {s?.gate.min_days ?? '—'} trading
            days with profit factor ≥ {s?.gate.min_pf ?? '—'}, no kill-switch trip and no infrastructure failures. Only then switch{' '}
            <code>EXECUTION_MODE=LIVE</code> on the server.
          </p>
          <p className="text-muted-foreground">Signal labels: taken = bought; rejected = failed filters or gate; blocked = risk rule (sector limit, kill-switch, cut-off); duplicate = stock already entered today.{s?.sizing.uncapped ? '' : ' Waiting = held for a later slot (budget or core-only window); overflow shadow = daily cap reached, tracked on paper only.'}</p>
        </Section>
      </div>
    </Page>
  )
}
