import { ChevronRight } from 'lucide-react'

import { PAGES } from '@/components/shell/NavRail'
import { Page } from '@/components/ui/page'
import { Panel } from '@/components/ui/panel'
import type { PageId } from '@/lib/router'

const BOTTOM_TABS: PageId[] = ['dashboard', 'today', 'positions', 'alerts']

export function MorePage({ onSelect }: { onSelect: (p: PageId) => void }) {
  return (
    <Page title="More">
      <Panel className="shrink-0">
        {PAGES.filter((p) => !BOTTOM_TABS.includes(p.id)).map(({ id, label, icon: Icon, blurb }) => (
          <button
            key={id}
            type="button"
            onClick={() => onSelect(id)}
            className="flex w-full items-center gap-3 border-b border-border/50 px-3 py-3 text-left hover:bg-accent"
          >
            <Icon className="size-5 text-primary" />
            <div className="flex-1">
              <div className="text-[13px] font-semibold">{label}</div>
              <div className="text-[11px] text-muted-foreground">{blurb}</div>
            </div>
            <ChevronRight className="size-4 text-muted-foreground" />
          </button>
        ))}
      </Panel>
    </Page>
  )
}
