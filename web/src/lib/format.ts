// Formatting helpers (Arbitrage design spec): ₹ with Indian grouping, U+2212 minus, IST times.
export const inr = (n: number | null | undefined, d = 0) =>
  n === null || n === undefined || Number.isNaN(n)
    ? '—'
    : (n < 0 ? '−' : '') + '₹' + Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d })

export const signedInr = (n: number | null | undefined, d = 0) =>
  n === null || n === undefined ? '—' : (n > 0 ? '+' : '') + inr(n, d)

export const num = (n: number | null | undefined, d = 2) =>
  n === null || n === undefined || Number.isNaN(n) ? '—' : n.toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d })

export const pct = (n: number | null | undefined, d = 2) =>
  n === null || n === undefined || Number.isNaN(n) ? '—' : `${n > 0 ? '+' : n < 0 ? '−' : ''}${Math.abs(n).toFixed(d)}%`

export const plainPct = (n: number | null | undefined, d = 1) =>
  n === null || n === undefined || Number.isNaN(n) ? '—' : `${n.toFixed(d)}%`

// Backend timestamps are naive IST (from the DB) or IST-offset ISO strings; treat naive as IST.
function parse(iso: string): Date {
  const s = iso.includes('T') || iso.length <= 10 ? iso : iso.replace(' ', 'T')
  if (s.length <= 10) return new Date(`${s}T00:00:00+05:30`)
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(s) ? s : `${s}+05:30`)
}

export const istTime = (d: Date | string = new Date()) =>
  (typeof d === 'string' ? parse(d) : d).toLocaleTimeString('en-GB', { timeZone: 'Asia/Kolkata' })

export const istHm = (d: Date | string = new Date()) =>
  (typeof d === 'string' ? parse(d) : d).toLocaleTimeString('en-GB', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit' })

export const istDateTime = (iso: string | null | undefined) =>
  iso ? parse(iso).toLocaleString('en-GB', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' }) : '—'

export const istDate = (iso: string | null | undefined) =>
  iso ? parse(iso).toLocaleDateString('en-GB', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', year: '2-digit' }) : '—'

export const todayIst = () => new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })

export const symbol = (ticker: string) => ticker.replace(/\.(NS|BO)$/, '')

export const humanize = (s: string | null | undefined) => (s ? s.replace(/_/g, ' ') : '—')

export const patternList = (p: string | null | undefined) => (p ? p.split(',').map((x) => x.trim()).filter(Boolean) : [])

export const isWin = (status: string) => status === 'WON' || status === 'EXPIRED_WIN'
export const isLoss = (status: string) => status === 'LOST' || status === 'EXPIRED_LOSS'
