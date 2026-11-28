import { Bell, Briefcase, CalendarClock, Ellipsis, LayoutDashboard } from 'lucide-react'

import { UnreadBadge } from '@/components/shell/NavRail'
import type { PageId } from '@/lib/router'
import { cn } from '@/lib/utils'

const TABS: Array<{ id: PageId; label: string; icon: typeof LayoutDashboard }> = [
  { id: 'dashboard', label: 'Home', icon: LayoutDashboard },
  { id: 'today', label: 'Today', icon: CalendarClock },
  { id: 'positions', label: 'Positions', icon: Briefcase },
  { id: 'alerts', label: 'Alerts', icon: Bell },
  { id: 'more', label: 'More', icon: Ellipsis },
]

// Pages reached from "More" keep that tab highlighted.
const MORE_PAGES: PageId[] = ['more', 'signals', 'trades', 'performance', 'gate', 'settings', 'help']

export function BottomNav({ page, onSelect }: { page: PageId; onSelect: (p: PageId) => void }) {
  return (
    <nav className="grid shrink-0 grid-cols-5 border-t border-border bg-panel pb-[env(safe-area-inset-bottom)]">
      {TABS.map(({ id, label, icon: Icon }) => {
        const active = id === 'more' ? MORE_PAGES.includes(page) : page === id
        return (
          <button
            key={id}
            type="button"
            onClick={() => onSelect(id)}
            aria-current={active ? 'page' : undefined}
            className={cn('relative flex min-h-14 flex-col items-center justify-center gap-0.5 text-[10px] font-semibold', active ? 'text-primary' : 'text-muted-foreground')}
          >
            <span className="relative">
              <Icon className="size-5" />
              {id === 'alerts' ? <UnreadBadge className="-right-2.5 -top-1.5" /> : null}
            </span>
            {label}
          </button>
        )
      })}
    </nav>
  )
}
