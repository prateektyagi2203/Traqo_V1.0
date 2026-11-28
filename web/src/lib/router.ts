// Path routing (/today, /positions …). The API serves index.html for any unknown path, and notification and
// OAuth redirects (/settings?fyers=ok) land on real paths.
import { useSyncExternalStore } from 'react'

export type PageId =
  | 'dashboard'
  | 'today'
  | 'signals'
  | 'positions'
  | 'trades'
  | 'performance'
  | 'gate'
  | 'alerts'
  | 'settings'
  | 'help'
  | 'more'

export const ALL_PAGE_IDS: PageId[] = ['dashboard', 'today', 'signals', 'positions', 'trades', 'performance', 'gate', 'alerts', 'settings', 'help', 'more']

export function pageFromPath(pathname = window.location.pathname): PageId {
  const id = pathname.replace(/^\/+/, '').split('/')[0]
  return ALL_PAGE_IDS.includes(id as PageId) ? (id as PageId) : 'dashboard'
}

const listeners = new Set<() => void>()
window.addEventListener('popstate', () => listeners.forEach((l) => l()))

export function navigate(to: string, replace = false): void {
  const url = new URL(to, window.location.origin)
  const next = url.pathname + url.search
  if (next === window.location.pathname + window.location.search) return
  if (replace) window.history.replaceState(null, '', next)
  else window.history.pushState(null, '', next)
  listeners.forEach((l) => l())
}

export function usePage(): PageId {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
    () => pageFromPath(),
  )
}

export function useSearch(): string {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
    () => window.location.search,
  )
}
