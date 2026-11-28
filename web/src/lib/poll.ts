// Polling hook for REST views (Traqo has no websocket: the engine runs as short cron jobs, so state changes at most
// a few times an hour). Polls pause while the app is hidden and refresh immediately when it comes back.
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react'

import { get } from '@/lib/api'

let online = true
const connListeners = new Set<() => void>()
function setOnline(v: boolean) {
  if (v === online) return
  online = v
  connListeners.forEach((l) => l())
}

/** False once a poll fails with a network error; true again on the next success. */
export function useServerReachable(): boolean {
  return useSyncExternalStore(
    (l) => {
      connListeners.add(l)
      return () => connListeners.delete(l)
    },
    () => online,
  )
}

export function usePoll<T>(path: string | null, intervalMs: number) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

  const reload = useCallback(async () => {
    if (!path) return
    try {
      setData(await get<T>(path))
      setError(null)
      setOnline(true)
    } catch (e) {
      if (e instanceof TypeError) setOnline(false)
      setError(e instanceof Error ? e.message : 'request failed')
    } finally {
      setLoading(false)
    }
  }, [path])

  useEffect(() => {
    setLoading(true)
    void reload()
    const id = setInterval(() => {
      if (!document.hidden) void reload()
    }, intervalMs)
    const onVisible = () => {
      if (!document.hidden) void reload()
    }
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('online', onVisible)
    return () => {
      clearInterval(id)
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('online', onVisible)
    }
  }, [reload, intervalMs])

  return { data, error, loading, reload }
}
