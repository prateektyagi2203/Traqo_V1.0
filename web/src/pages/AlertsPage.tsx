import { useState } from 'react'
import { CheckCheck } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Chip } from '@/components/ui/kit'
import { Empty, Page } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import { Tag } from '@/components/ui/tag'
import type { NotificationKind } from '@/lib/api'
import { humanize, istDateTime } from '@/lib/format'
import { ALARMING, markAllRead, useInbox } from '@/lib/notifications'
import { navigate } from '@/lib/router'
import { cn } from '@/lib/utils'

const KIND_TONE: Partial<Record<NotificationKind, 'profit' | 'loss' | 'warn' | 'info' | 'muted'>> = {
  trade_entered: 'info',
  trade_exited: 'profit',
  sl_exit: 'loss',
  kill_switch: 'loss',
  login_needed: 'warn',
  bot_ready: 'info',
  run_failure: 'loss',
  daily_summary: 'muted',
  weekly_report: 'muted',
}

export function AlertsPage() {
  const inbox = useInbox()
  const [tab, setTab] = useState<'inbox' | 'engine'>('inbox')
  const [onlyAlarming, setOnlyAlarming] = useState(false)
  const items = [...inbox.items].reverse().filter((n) => !onlyAlarming || ALARMING.has(n.kind))

  return (
    <Page
      title="Alerts"
      actions={
        <Button size="sm" variant="outline" disabled={inbox.unread === 0} onClick={() => void markAllRead()}>
          <CheckCheck className="size-4" /> Mark all read
        </Button>
      }
    >
      <div className="flex flex-wrap gap-1.5">
        <Chip active={tab === 'inbox'} onClick={() => setTab('inbox')}>
          inbox {inbox.unread > 0 ? `(${inbox.unread} new)` : ''}
        </Chip>
        <Chip active={tab === 'engine'} onClick={() => setTab('engine')}>
          engine log
        </Chip>
        {tab === 'inbox' ? (
          <Chip active={onlyAlarming} onClick={() => setOnlyAlarming(!onlyAlarming)}>
            problems only
          </Chip>
        ) : null}
      </div>
      {tab === 'inbox' ? (
        <Panel title="Notifications" className="shrink-0">
          {items.length === 0 ? (
            <Empty>{inbox.loaded ? 'Nothing here yet. Entries, exits, failures and daily summaries will appear here.' : 'Loading…'}</Empty>
          ) : (
            items.map((n) => (
              <button
                key={n.id}
                type="button"
                onClick={() => n.url && navigate(n.url)}
                className={cn('flex w-full flex-col gap-0.5 border-b border-border/50 px-3 py-2 text-left hover:bg-accent', n.id > inbox.readUpto && 'bg-primary/5')}
              >
                <div className="flex items-center gap-2">
                  {n.id > inbox.readUpto ? <span className="size-1.5 rounded-full bg-primary" /> : null}
                  <span className="flex-1 text-[12px] font-medium">{n.title}</span>
                  <Tag tone={KIND_TONE[n.kind] ?? 'muted'}>{humanize(n.kind)}</Tag>
                </div>
                {n.body ? <div className="whitespace-pre-line text-[11px] text-muted-foreground">{n.body}</div> : null}
                <div className="num text-[10px] text-muted-foreground">{istDateTime(n.ts)}</div>
              </button>
            ))
          )}
        </Panel>
      ) : (
        <Panel title="Engine alerts log (newest first, last 200)" className="shrink-0">
          {inbox.engineAlerts.length === 0 ? (
            <Empty>No engine alerts</Empty>
          ) : (
            <pre className="max-h-[70vh] overflow-auto whitespace-pre-wrap p-3 font-mono text-[11px] leading-relaxed">{inbox.engineAlerts.join('\n')}</pre>
          )}
        </Panel>
      )}
    </Page>
  )
}
