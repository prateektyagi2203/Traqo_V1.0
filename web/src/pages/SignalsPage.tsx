import { useMemo, useState } from 'react'

import { DataTable, type DataTableColumn } from '@/components/ui/data-table'
import { Chip } from '@/components/ui/kit'
import { ErrorLine, Field, Page, inputClass } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import { qs, type SignalRow, type SignalStatus, type SignalsView } from '@/lib/api'
import { humanize, num, plainPct, symbol } from '@/lib/format'
import { usePoll } from '@/lib/poll'

const STATUS_TONE: Record<SignalStatus, 'profit' | 'warn' | 'muted' | 'loss' | 'info'> = {
  taken: 'profit',
  waiting: 'info',
  rejected: 'muted',
  blocked: 'warn',
  duplicate: 'muted',
  overflow_shadow: 'muted',
  order_failed: 'loss',
}
const STATUSES: SignalStatus[] = ['taken', 'waiting', 'blocked', 'rejected', 'overflow_shadow', 'duplicate', 'order_failed']

export function SignalsPage() {
  const [date, setDate] = useState('')
  const [status, setStatus] = useState<SignalStatus | ''>('')
  const [slot, setSlot] = useState('')
  const { data, error } = usePoll<SignalsView>(`/api/signals${qs({ date, status, scan_time: slot })}`, 60_000)
  const slots = useMemo(() => [...new Set((data?.signals ?? []).map((s) => s.scan_time).filter(Boolean) as string[])].sort(), [data])

  const cols: DataTableColumn<SignalRow>[] = [
    {
      key: 'sym',
      header: 'Stock',
      mobileTitle: true,
      render: (r) => (
        <span className="flex items-center gap-2">
          <span className="font-mono font-semibold">{symbol(r.ticker)}</span>
          <Tag tone={STATUS_TONE[r.status]}>{humanize(r.status)}</Tag>
          {r.core_pattern ? <Tag tone="primary">core</Tag> : null}
        </span>
      ),
    },
    { key: 'slot', header: 'Slot', render: (r) => r.scan_time ?? '—' },
    { key: 'hz', header: 'Horizon', render: (r) => r.horizon_label ?? '—' },
    { key: 'pat', header: 'Pattern', render: (r) => <span className="text-[11px]">{humanize(r.patterns)}</span> },
    { key: 'conf', header: 'Conf', render: (r) => r.confidence ?? '—' },
    { key: 'wr', header: 'Pred. win', numeric: true, render: (r) => plainPct(r.predicted_win_rate) },
    { key: 'px', header: 'Price', numeric: true, render: (r) => num(r.entry_price) },
    {
      key: 'why',
      header: 'Why',
      render: (r) => <span className="whitespace-normal text-[11px] text-muted-foreground">{r.reasons.length ? r.reasons.join(' · ') : r.status === 'taken' ? 'passed all filters' : '—'}</span>,
    },
  ]

  return (
    <Page
      title="Signals"
      actions={
        <Field label="Date">
          <select className={inputClass} value={date || data?.date || ''} onChange={(e) => setDate(e.target.value)}>
            {(data?.dates ?? []).map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </Field>
      }
    >
      <ErrorLine error={error} />
      <div className="flex flex-wrap items-center gap-1.5">
        <Chip active={status === ''} onClick={() => setStatus('')}>
          all {Object.values(data?.counts ?? {}).reduce((a, b) => a + (b ?? 0), 0)}
        </Chip>
        {STATUSES.map((s) => (
          <Chip key={s} active={status === s} onClick={() => setStatus(status === s ? '' : s)}>
            {humanize(s)} {data?.counts[s] ?? 0}
          </Chip>
        ))}
        <span className="mx-1 h-4 w-px bg-border" />
        <Chip active={slot === ''} onClick={() => setSlot('')}>
          all slots
        </Chip>
        {slots.map((s) => (
          <Chip key={s} active={slot === s} onClick={() => setSlot(slot === s ? '' : s)}>
            {s}
          </Chip>
        ))}
      </div>
      <Panel title={`Signals ${data?.date ?? ''}`} className="shrink-0">
        <DataTable columns={cols} rows={data?.signals ?? []} rowKey={(r) => r.id} emptyMessage="No signals logged for this date" />
      </Panel>
      <p className="text-[11px] text-muted-foreground">
        Every candidate the scanner found is logged with its outcome. <b>Rejected</b> = failed the BTST Core rules (horizon, pattern, sector, confidence)
        and a sample is shadow-tracked. <b>Blocked</b> = passed the rules but a risk guard stopped it (kill-switch, loss limits, sector limit, cut-off).{' '}
        <b>Waiting</b> = valid but held for a later slot (core-only window or slot budget full). <b>Overflow shadow</b> = daily cap reached at the final
        slot. <b>Duplicate</b> = stock already entered today.
      </p>
    </Page>
  )
}
