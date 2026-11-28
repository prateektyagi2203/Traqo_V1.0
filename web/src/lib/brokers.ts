// Broker OAuth from the PWA. An installed app opens the broker page in the system browser, and iOS blocks a
// window.open that follows an await, so in standalone mode the login URL is fetched ahead of time and refreshed before
// its one-time state (15 min TTL on the server) expires.
import { useCallback, useEffect, useRef, useState } from 'react'

import { toast } from '@/components/ui/toast'
import { get } from '@/lib/api'
import { isStandalone } from '@/lib/pwa'

export type Broker = 'fyers' | 'kite'
const LABEL: Record<Broker, string> = { fyers: 'FYERS', kite: 'Zerodha Kite' }
const REFRESH_MS = 10 * 60 * 1000

export function useBrokerLogin(broker: Broker, needed: boolean) {
  const standalone = isStandalone()
  const url = useRef<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (!standalone || !needed) return
    const fetchUrl = () =>
      get<{ login_url: string }>(`/auth/${broker}/login?format=json`)
        .then((r) => (url.current = r.login_url))
        .catch(() => (url.current = null))
    void fetchUrl()
    const id = setInterval(fetchUrl, REFRESH_MS)
    return () => clearInterval(id)
  }, [broker, standalone, needed])

  const login = useCallback(async () => {
    if (standalone && url.current) {
      window.open(url.current, '_blank', 'noopener')
      url.current = null
      toast(`Finish the ${LABEL[broker]} login in the browser, then come back here`, 'info')
      return
    }
    setBusy(true)
    try {
      const { login_url } = await get<{ login_url: string }>(`/auth/${broker}/login?format=json`)
      window.location.href = login_url
    } catch (e) {
      toast(e instanceof Error ? e.message : `Could not start ${LABEL[broker]} login`, 'error')
      setBusy(false)
    }
  }, [broker, standalone])

  return { login, busy }
}
