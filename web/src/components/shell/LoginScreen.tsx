import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { post } from '@/lib/api'

export function LoginScreen({ onLoggedIn }: { onLoggedIn: () => void }) {
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await post('/web/login', { password, remember })
      onLoggedIn()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Login failed')
      setBusy(false)
    }
  }

  return (
    <div className="flex h-full items-center justify-center px-4">
      <form onSubmit={submit} className="w-full max-w-80 border border-border bg-panel p-5">
        <div className="mb-4 flex items-center gap-3">
          <img src="/traqo-logo.svg" alt="" className="size-10 rounded-lg" />
          <div>
            <div className="text-[17px] font-bold tracking-tight text-primary">Traqo</div>
            <div className="panel-title">BTST trading desk</div>
          </div>
        </div>
        <input
          type="password"
          autoFocus
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          placeholder="Password"
          className="mb-3 h-11 w-full border border-input bg-background px-3 text-[16px] outline-none focus:border-primary md:h-9 md:text-[13px]"
        />
        <label className="mb-3 flex items-center gap-2 text-[12px] text-muted-foreground">
          <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} className="size-4 accent-[var(--primary)]" />
          Remember this device for 30 days
        </label>
        {error ? <div className="mb-3 text-[12px] text-loss">{error}</div> : null}
        <Button type="submit" size="lg" className="w-full" disabled={busy || !password}>
          Sign in
        </Button>
      </form>
    </div>
  )
}
