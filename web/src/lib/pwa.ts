// PWA runtime: service-worker registration with an explicit "update available" step, install-prompt capture, and the
// bridge for messages the worker sends (notification taps, incoming pushes).
import { useSyncExternalStore } from 'react'
import type { Workbox } from 'workbox-window'

import { loadInbox } from '@/lib/notifications'
import { navigate } from '@/lib/router'

interface PwaState {
  updateAvailable: boolean
  canInstall: boolean
}

interface BeforeInstallPromptEvent extends Event {
  prompt: () => Promise<void>
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
}

const UPDATE_CHECK_MS = 30 * 60 * 1000

let state: PwaState = { updateAvailable: false, canInstall: false }
const listeners = new Set<() => void>()
let workbox: Workbox | null = null
let installEvent: BeforeInstallPromptEvent | null = null

function set(next: Partial<PwaState>) {
  state = { ...state, ...next }
  for (const listener of listeners) listener()
}

export function isStandalone(): boolean {
  const nav = navigator as Navigator & { standalone?: boolean }
  return window.matchMedia('(display-mode: standalone)').matches || nav.standalone === true
}

export function isIos(): boolean {
  return /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
}

export async function registerPwa(): Promise<void> {
  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault()
    installEvent = event as BeforeInstallPromptEvent
    set({ canInstall: true })
  })
  window.addEventListener('appinstalled', () => {
    installEvent = null
    set({ canInstall: false })
  })

  if (!('serviceWorker' in navigator)) return

  navigator.serviceWorker.addEventListener('message', (event: MessageEvent) => {
    const data = event.data as { type?: string; url?: string } | undefined
    if (data?.type === 'navigate' && data.url) {
      navigate(data.url)
      void loadInbox()
    } else if (data?.type === 'push') {
      void loadInbox()
    }
  })

  if (!import.meta.env.PROD) return
  const { Workbox } = await import('workbox-window')
  workbox = new Workbox('/sw.js')
  workbox.addEventListener('waiting', () => set({ updateAvailable: true }))
  workbox.addEventListener('controlling', () => window.location.reload())
  const registration = await workbox.register()

  const check = () => void registration?.update().catch(() => {})
  setInterval(check, UPDATE_CHECK_MS)
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) check()
  })
}

export function applyUpdate(): void {
  if (workbox) workbox.messageSkipWaiting()
  else window.location.reload()
}

export async function promptInstall(): Promise<boolean> {
  if (!installEvent) return false
  await installEvent.prompt()
  const { outcome } = await installEvent.userChoice
  installEvent = null
  set({ canInstall: false })
  return outcome === 'accepted'
}

export function usePwa(): PwaState {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    () => state,
  )
}
