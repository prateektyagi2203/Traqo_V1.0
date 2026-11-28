import * as React from 'react'

export function Modal({ title, onClose, children }: { title: string; onClose: () => void; children: React.ReactNode }) {
  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-foreground/30" onClick={onClose}>
      <div className="w-[min(420px,calc(100vw-2rem))] border border-border bg-popover" onClick={(e) => e.stopPropagation()}>
        <div className="flex h-9 items-center border-b border-border px-4">
          <span className="panel-title">{title}</span>
        </div>
        <div className="p-4">{children}</div>
      </div>
    </div>
  )
}

export function SideSheet({ title, onClose, children }: { title: string; onClose: () => void; children: React.ReactNode }) {
  return (
    <div className="fixed inset-0 z-30 flex justify-end bg-foreground/20" onClick={onClose}>
      <div className="flex h-full w-full max-w-[560px] flex-col border-l border-border bg-popover" onClick={(e) => e.stopPropagation()}>
        <div className="flex h-10 shrink-0 items-center justify-between border-b border-border px-4">
          <span className="panel-title">{title}</span>
          <button type="button" onClick={onClose} className="text-[11px] text-muted-foreground hover:text-foreground">
            CLOSE ✕
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto p-4">{children}</div>
      </div>
    </div>
  )
}
