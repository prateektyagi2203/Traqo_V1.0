// Notification inbox shared by the badge, the Alerts page and the toasts. The server owns the inbox and the read
// marker, so every device shows the same list and unread count; this module only mirrors it.
import { useSyncExternalStore } from 'react'

import { toast } from '@/components/ui/toast'
import { get, post, type AlertsView, type NotificationKind, type NotificationRow } from '@/lib/api'

interface InboxState {
  items: NotificationRow[]
  unread: number
  readUpto: number
  engineAlerts: string[]
  loaded: boolean
}

const MAX_ITEMS = 300
const POLL_MS = 60_000
export const ALARMING: ReadonlySet<NotificationKind> = new Set(['kill_switch', 'login_needed', 'run_failure', 'sl_exit'])

let state: InboxState = { items: [], unread: 0, readUpto: 0, engineAlerts: [], loaded: false }
const listeners = new Set<() => void>()
let timer: ReturnType<typeof setInterval> | null = null

function set(next: InboxState) {
  state = next
  for (const listener of listeners) listener()
  const nav = navigator as Navigator & { setAppBadge?: (n: number) => Promise<void>; clearAppBadge?: () => Promise<void> }
  if (state.unread > 0) void nav.setAppBadge?.(state.unread).catch(() => {})
  else void nav.clearAppBadge?.().catch(() => {})
}

export async function loadInbox(): Promise<void> {
  try {
    const data = await get<AlertsView>('/api/alerts?limit=200')
    const known = new Set(state.items.map((n) => n.id))
    const fresh = state.loaded ? data.notifications.filter((n) => !known.has(n.id)) : []
    const items = [...data.notifications].sort((a, b) => a.id - b.id).slice(-MAX_ITEMS)
    set({ items, unread: data.unread, readUpto: data.read_upto, engineAlerts: data.engine_alerts, loaded: true })
    // New items while the app is open (push already showed a system notification if it was closed).
    if (!document.hidden) {
      for (const row of fresh.slice(-3)) toast(`${row.title}${row.body ? ` — ${row.body}` : ''}`, ALARMING.has(row.kind) ? 'error' : 'info')
    }
  } catch {
    /* offline or logged out: the next poll retries */
  }
}

export function startInbox(): void {
  void loadInbox()
  if (!timer) {
    timer = setInterval(() => {
      if (!document.hidden) void loadInbox()
    }, POLL_MS)
  }
}

export function stopInbox(): void {
  if (timer) clearInterval(timer)
  timer = null
  set({ items: [], unread: 0, readUpto: 0, engineAlerts: [], loaded: false })
}

export async function markAllRead(): Promise<void> {
  const upto = state.items.length ? state.items[state.items.length - 1].id : 0
  set({ ...state, unread: 0, readUpto: upto })
  try {
    await post('/api/notifications/read', { upto })
  } catch {
    void loadInbox()
  }
}

export function useInbox(): InboxState {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    () => state,
  )
}
