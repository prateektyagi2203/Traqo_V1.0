import { useCallback, useEffect, useState } from 'react'

import { BottomNav } from '@/components/shell/BottomNav'
import { LoginScreen } from '@/components/shell/LoginScreen'
import { NavRail, PAGES } from '@/components/shell/NavRail'
import { KillDialog, MobileHeader, StatusBar } from '@/components/shell/StatusBar'
import { StatusBanners } from '@/components/shell/StatusBanners'
import { Toaster, toast } from '@/components/ui/toast'
import { get, setUnauthorizedHandler, type StatusView, type WebMe } from '@/lib/api'
import { AppContext } from '@/lib/app-context'
import { useIsMobile } from '@/lib/media'
import { startInbox, stopInbox } from '@/lib/notifications'
import { usePoll } from '@/lib/poll'
import { navigate, usePage, type PageId } from '@/lib/router'
import { AlertsPage } from '@/pages/AlertsPage'
import { DashboardPage } from '@/pages/DashboardPage'
import { GatePage } from '@/pages/GatePage'
import { HelpPage } from '@/pages/HelpPage'
import { MorePage } from '@/pages/MorePage'
import { PerformancePage } from '@/pages/PerformancePage'
import { PositionsPage } from '@/pages/PositionsPage'
import { SettingsPage } from '@/pages/SettingsPage'
import { SignalsPage } from '@/pages/SignalsPage'
import { TodayPage } from '@/pages/TodayPage'
import { TradesPage } from '@/pages/TradesPage'

const BROKER_LABEL = { fyers: 'FYERS', kite: 'Zerodha Kite' } as const

function Desk({ onUnauthenticated }: { onUnauthenticated: () => void }) {
  const mobile = useIsMobile()
  const status = usePoll<StatusView>('/api/status', 30_000)
  const page = usePage()
  const [killOpen, setKillOpen] = useState(false)
  const select = useCallback((p: PageId) => navigate(p === 'dashboard' ? '/' : `/${p}`), [])

  useEffect(() => {
    startInbox()
    return () => stopInbox()
  }, [])

  // Outcome of a broker OAuth round trip: the server redirects to /settings?fyers=ok|error&msg=… (or kite=).
  const reloadStatus = status.reload
  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    for (const broker of ['fyers', 'kite'] as const) {
      const outcome = params.get(broker)
      if (!outcome) continue
      if (outcome === 'ok') toast(`${BROKER_LABEL[broker]} login successful`, 'success')
      else toast(`${BROKER_LABEL[broker]} login failed: ${params.get('msg') ?? 'unknown error'}`, 'error')
      navigate(window.location.pathname, true)
      void reloadStatus()
    }
  }, [reloadStatus])

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const target = e.target as HTMLElement
      if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || e.metaKey || e.ctrlKey || e.altKey) return
      const index = Number(e.key) - 1
      if (index >= 0 && index < 9 && index < PAGES.length) select(PAGES[index].id)
      if (e.key.toLowerCase() === 'k') setKillOpen(true)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [select])

  return (
    <AppContext.Provider value={{ status: status.data, reloadStatus: () => void status.reload(), onUnauthenticated }}>
      <div className="flex h-full flex-col">
        {mobile ? <MobileHeader /> : <StatusBar onUnauthenticated={onUnauthenticated} setKillOpen={setKillOpen} />}
        <StatusBanners />
        <div className="flex min-h-0 flex-1">
          {mobile ? null : <NavRail page={page} onSelect={select} />}
          <main className="min-w-0 flex-1 overflow-hidden">
            {page === 'dashboard' ? <DashboardPage /> : null}
            {page === 'today' ? <TodayPage /> : null}
            {page === 'signals' ? <SignalsPage /> : null}
            {page === 'positions' ? <PositionsPage /> : null}
            {page === 'trades' ? <TradesPage /> : null}
            {page === 'performance' ? <PerformancePage /> : null}
            {page === 'gate' ? <GatePage /> : null}
            {page === 'alerts' ? <AlertsPage /> : null}
            {page === 'settings' ? <SettingsPage setKillOpen={setKillOpen} /> : null}
            {page === 'help' ? <HelpPage /> : null}
            {page === 'more' ? <MorePage onSelect={select} /> : null}
          </main>
        </div>
        {mobile ? <BottomNav page={page} onSelect={select} /> : null}
        {killOpen ? <KillDialog onClose={() => setKillOpen(false)} /> : null}
      </div>
    </AppContext.Provider>
  )
}

export default function App() {
  const [auth, setAuth] = useState<'loading' | 'login' | 'ready'>('loading')

  useEffect(() => {
    setUnauthorizedHandler(() => setAuth('login'))
    get<WebMe>('/web/me')
      .then((me) => setAuth(!me.auth_required || me.authenticated ? 'ready' : 'login'))
      .catch(() => setAuth('login'))
  }, [])

  return (
    <>
      {auth === 'login' ? <LoginScreen onLoggedIn={() => setAuth('ready')} /> : null}
      {auth === 'ready' ? <Desk onUnauthenticated={() => setAuth('login')} /> : null}
      <Toaster />
    </>
  )
}
