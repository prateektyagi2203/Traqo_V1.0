// Web Push client: permission, subscription lifecycle and what this device/browser can actually do.
import { useCallback, useEffect, useState } from 'react'

import { get, post } from '@/lib/api'
import { isIos, isStandalone } from '@/lib/pwa'

export type PushStatus =
  | 'unsupported' // browser has no Push API
  | 'ios-needs-install' // iPhone/iPad: push only works once added to the Home Screen
  | 'server-disabled' // VAPID keys not configured on the server
  | 'denied' // user blocked notifications in the browser/OS
  | 'off' // available, not subscribed on this device
  | 'on'

interface PushConfig {
  push_enabled: boolean
  public_key: string | null
  subscribed: boolean
}

function urlBase64ToBytes(value: string): Uint8Array<ArrayBuffer> {
  const padded = value + '='.repeat((4 - (value.length % 4)) % 4)
  const raw = atob(padded.replace(/-/g, '+').replace(/_/g, '/'))
  const bytes = new Uint8Array(new ArrayBuffer(raw.length))
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i)
  return bytes
}

function pushApiAvailable(): boolean {
  return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window
}

async function currentSubscription(): Promise<PushSubscription | null> {
  const registration = await navigator.serviceWorker.getRegistration()
  return (await registration?.pushManager.getSubscription()) ?? null
}

function sendToServer(subscription: PushSubscription): Promise<unknown> {
  const json = subscription.toJSON()
  return post('/api/push/subscribe', { endpoint: json.endpoint, keys: json.keys })
}

async function resolveStatus(config: PushConfig): Promise<PushStatus> {
  if (isIos() && !isStandalone()) return 'ios-needs-install'
  if (!pushApiAvailable()) return 'unsupported'
  if (!config.push_enabled) return 'server-disabled'
  if (Notification.permission === 'denied') return 'denied'
  if (Notification.permission !== 'granted') return 'off'
  const subscription = await currentSubscription()
  if (!subscription) return 'off'
  // Re-register on every load so the server always holds the browser's current endpoint (they rotate).
  void sendToServer(subscription).catch(() => {})
  return 'on'
}

export function usePush() {
  const [status, setStatus] = useState<PushStatus | 'loading'>('loading')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try {
      setStatus(await resolveStatus(await get<PushConfig>('/api/push/config')))
    } catch {
      setStatus('unsupported')
    }
  }, [])

  useEffect(() => {
    void refresh()
  }, [refresh])

  // Must be called from a tap: iOS refuses the permission prompt otherwise.
  const enable = useCallback(async () => {
    setBusy(true)
    setError(null)
    try {
      const config = await get<PushConfig>('/api/push/config')
      if (!config.public_key) throw new Error('Server has no VAPID key configured')
      const permission = await Notification.requestPermission()
      if (permission !== 'granted') {
        setStatus(permission === 'denied' ? 'denied' : 'off')
        return
      }
      const registration = await navigator.serviceWorker.ready
      const subscription =
        (await registration.pushManager.getSubscription()) ??
        (await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlBase64ToBytes(config.public_key) }))
      await sendToServer(subscription)
      setStatus('on')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not enable notifications')
    } finally {
      setBusy(false)
    }
  }, [])

  const disable = useCallback(async () => {
    setBusy(true)
    setError(null)
    try {
      const subscription = await currentSubscription()
      if (subscription) {
        await post('/api/push/unsubscribe', { endpoint: subscription.endpoint })
        await subscription.unsubscribe()
      }
      setStatus('off')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not turn off notifications')
    } finally {
      setBusy(false)
    }
  }, [])

  const sendTest = useCallback(async () => {
    setError(null)
    try {
      const { delivered } = await post<{ delivered: boolean }>('/api/push/test')
      if (!delivered) setError('The server could not deliver to this device. Turn notifications off and on again.')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Test failed')
    }
  }, [])

  return { status, busy, error, enable, disable, sendTest, refresh }
}
