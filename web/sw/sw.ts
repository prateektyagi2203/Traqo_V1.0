/// <reference lib="webworker" />
// Service worker: caches only the static app shell (so it opens instantly and installs as an app) and shows push
// notifications. It never caches or intercepts /api, /auth or /web, so the phone always reads live server state.
import { cleanupOutdatedCaches, createHandlerBoundToURL, precacheAndRoute } from 'workbox-precaching'
import { NavigationRoute, registerRoute } from 'workbox-routing'

declare const self: ServiceWorkerGlobalScope

interface PushPayload {
  id: number
  kind: string
  title: string
  body: string
  url: string | null
  tag: string
  ts: string
}

const URGENT = new Set(['kill_switch', 'login_needed', 'run_failure'])
const LIVE_PATHS = /^\/(api|auth|web)(\/|$)/
const DEFAULT_URL = '/alerts'

precacheAndRoute(self.__WB_MANIFEST)
cleanupOutdatedCaches()
registerRoute(new NavigationRoute(createHandlerBoundToURL('/index.html'), { denylist: [LIVE_PATHS] }))

// A new worker waits so the page can offer "Update available" instead of swapping code underneath the user.
self.addEventListener('message', (event) => {
  if (event.data?.type === 'SKIP_WAITING') void self.skipWaiting()
})

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim())
})

self.addEventListener('push', (event) => {
  let payload: PushPayload
  try {
    payload = event.data?.json() as PushPayload
  } catch {
    payload = { id: 0, kind: 'info', title: 'Traqo', body: event.data?.text() ?? '', url: DEFAULT_URL, tag: 'generic', ts: '' }
  }
  const urgent = URGENT.has(payload.kind)
  event.waitUntil(
    (async () => {
      // iOS requires every push to surface a visible notification, so always show one; the tag collapses duplicates.
      await self.registration.showNotification(payload.title, {
        body: payload.body,
        tag: payload.tag,
        icon: '/pwa-192.png',
        badge: '/badge-96.png',
        data: { url: payload.url ?? DEFAULT_URL, id: payload.id },
        requireInteraction: urgent,
      })
      const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
      for (const client of windows) client.postMessage({ type: 'push', notification: payload })
    })(),
  )
})

self.addEventListener('notificationclick', (event) => {
  event.notification.close()
  const url = new URL((event.notification.data?.url as string | undefined) ?? DEFAULT_URL, self.location.origin).href
  event.waitUntil(
    (async () => {
      const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
      const existing = windows.find((client) => new URL(client.url).origin === self.location.origin)
      if (existing) {
        await existing.focus()
        existing.postMessage({ type: 'navigate', url })
        return
      }
      await self.clients.openWindow(url)
    })(),
  )
})
