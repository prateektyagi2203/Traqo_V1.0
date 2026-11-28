import { useSyncExternalStore } from 'react'

import { cn } from '@/lib/utils'

type Tone = 'info' | 'success' | 'error'
interface ToastItem {
  id: number
  message: string
  tone: Tone
}

let items: ToastItem[] = []
let nextId = 1
const listeners = new Set<() => void>()

function emit() {
  for (const l of listeners) l()
}

export function toast(message: string, tone: Tone = 'info') {
  const id = nextId++
  items = [...items, { id, message, tone }]
  emit()
  setTimeout(() => {
    items = items.filter((t) => t.id !== id)
    emit()
  }, 5000)
}

export function Toaster() {
  const current = useSyncExternalStore(
    (l) => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
    () => items,
  )
  return (
    <div className="pointer-events-none fixed inset-x-3 bottom-[calc(4.75rem+env(safe-area-inset-bottom))] z-50 flex flex-col gap-2 md:inset-x-auto md:bottom-4 md:right-4">
      {current.map((t) => (
        <div
          key={t.id}
          className={cn(
            'pointer-events-auto max-w-sm border bg-popover px-3 py-2 text-[12px]',
            t.tone === 'success' && 'border-profit text-profit',
            t.tone === 'error' && 'border-loss text-loss',
            t.tone === 'info' && 'border-border text-foreground',
          )}
        >
          {t.message}
        </div>
      ))}
    </div>
  )
}
