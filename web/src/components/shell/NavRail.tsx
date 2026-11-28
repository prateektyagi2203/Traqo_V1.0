import {
  Bell,
  BookOpen,
  Briefcase,
  CalendarClock,
  CircleHelp,
  Gauge,
  LayoutDashboard,
  LineChart,
  Radar,
  Settings,
} from 'lucide-react'

import { useInbox } from '@/lib/notifications'
import type { PageId } from '@/lib/router'
import { cn } from '@/lib/utils'

export const PAGES: Array<{ id: PageId; label: string; icon: typeof LayoutDashboard; blurb: string }> = [
  { id: 'dashboard', label: 'Dashboard', icon: LayoutDashboard, blurb: 'Health lights, P&L, gate progress' },
  { id: 'today', label: 'Today', icon: CalendarClock, blurb: 'Scan slots, entries and exits today' },
  { id: 'signals', label: 'Signals', icon: Radar, blurb: 'Every signal and why it was taken or skipped' },
  { id: 'positions', label: 'Positions', icon: Briefcase, blurb: 'Open trades, live P&L, manual exit' },
  { id: 'trades', label: 'Trades & Journal', icon: BookOpen, blurb: 'History, notes, Excel download' },
  { id: 'performance', label: 'Performance', icon: LineChart, blurb: 'Equity curve and breakdowns' },
  { id: 'gate', label: 'Go-Live Gate', icon: Gauge, blurb: 'Paper → live readiness checklist' },
  { id: 'alerts', label: 'Alerts', icon: Bell, blurb: 'Notification inbox and engine log' },
  { id: 'settings', label: 'Settings', icon: Settings, blurb: 'Brokers, kill-switch, notifications' },
  { id: 'help', label: 'Help', icon: CircleHelp, blurb: 'Strategy guide and daily routine' },
]

export function UnreadBadge({ className }: { className?: string }) {
  const { unread } = useInbox()
  if (unread <= 0) return null
  return (
    <span className={cn('num absolute flex min-w-4 items-center justify-center rounded-full bg-loss px-1 text-[9px] font-bold leading-4 text-primary-foreground', className)}>
      {unread > 99 ? '99+' : unread}
    </span>
  )
}

export function NavRail({ page, onSelect }: { page: PageId; onSelect: (p: PageId) => void }) {
  return (
    <nav className="flex w-14 shrink-0 flex-col items-center gap-1 overflow-y-auto border-r border-border bg-panel py-2">
      {PAGES.map(({ id, label, icon: Icon }, i) => (
        <button
          key={id}
          type="button"
          title={i < 9 ? `${label} (${i + 1})` : label}
          onClick={() => onSelect(id)}
          className={cn('relative flex size-10 shrink-0 items-center justify-center rounded-md hover:bg-accent', page === id && 'bg-accent text-primary')}
        >
          <Icon className="size-[18px]" />
          {id === 'alerts' ? <UnreadBadge className="-right-0.5 top-0.5" /> : null}
        </button>
      ))}
    </nav>
  )
}
