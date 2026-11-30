// Typed REST client for traqo_api.py. A 401 anywhere means the web login expired.
export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

let onUnauthorized: () => void = () => {}
export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    credentials: 'same-origin',
    ...init,
    headers: { ...(init?.body ? { 'Content-Type': 'application/json' } : {}), ...init?.headers },
  })
  if (response.status === 401 && !path.startsWith('/web/')) onUnauthorized()
  if (!response.ok) {
    let detail = response.statusText
    try {
      const body = (await response.json()) as { detail?: unknown }
      if (typeof body.detail === 'string') detail = body.detail
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(response.status, detail)
  }
  return (await response.json()) as T
}

export const get = <T>(path: string) => request<T>(path)
export const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'POST', body: JSON.stringify(body ?? {}) })
export const put = <T>(path: string, body: unknown) => request<T>(path, { method: 'PUT', body: JSON.stringify(body) })
export const del = <T>(path: string) => request<T>(path, { method: 'DELETE' })

export function qs(params: Record<string, string | number | null | undefined>): string {
  const entries = Object.entries(params).filter(([, v]) => v !== null && v !== undefined && v !== '')
  return entries.length ? '?' + new URLSearchParams(entries.map(([k, v]) => [k, String(v)])).toString() : ''
}

// ---- response shapes (mirror traqo_api.py) ----

export interface WebMe {
  auth_required: boolean
  authenticated: boolean
  device_id: string | null
}

export type LightState = 'ok' | 'warn' | 'error' | 'off'
export interface Light {
  state: LightState
  label: string
  detail: string
}
export type LightKey = 'server' | 'fyers' | 'kite' | 'bot' | 'exit_watch' | 'kill_switch'
export type Phase = 'WEEKEND' | 'HOLIDAY' | 'PRE_MARKET' | 'MARKET_OPEN' | 'CLOSED' | string
export type Mode = 'PAPER' | 'LIVE'

export interface StatusView {
  server_time: string
  phase: Phase
  mode: Mode
  version: string
  trading_day: boolean
  next_slot: string | null
  lights: Record<LightKey, Light & Record<string, unknown>>
  all_ok: boolean
  session?: { stopped: boolean; stopped_at: string | null; open_positions: number }
}

export interface SessionStartResult {
  started: boolean
  was_stopped: boolean
  catch_up: { queued: boolean; slot: string | null; kind: string | null; reason: string | null } | null
}

export interface Trade {
  id: number
  ticker: string
  sector: string | null
  direction: string
  horizon_label: string
  patterns: string | null
  entry_price: number
  target_price: number
  sl_price: number
  predicted_win_rate: number | null
  confidence: string | null
  n_matches: number | null
  entry_date: string
  expiry_date: string | null
  status: string
  exit_price: number | null
  exit_date: string | null
  exit_reason: string | null
  exit_time: string | null
  actual_return_pct: number | null
  entry_regime: string | null
  quantity: number | null
  position_value: number | null
  position_value_used: number
  exec_mode: Mode | null
  broker_order_id: string | null
  broker_exit_order_id: string | null
  entry_scan_time: string | null
  gross_return_pct?: number
  cost_pct?: number
  charges_rs?: number
  net_pnl_rs?: number
  journal?: { note: string; tags: string[]; updated_at: string } | null
}

export interface Position extends Trade {
  gap_exit_level: number | null
  days_held: number
  production: boolean
  ltp: number | null
  unrealised_pct: number | null
  unrealised_rs: number | null
  to_sl_pct: number | null
  to_target_pct: number | null
}

export interface PositionsView {
  positions: Position[]
  unrealised_rs: number
  quotes_live: boolean
  fyers_ready?: boolean
  deployed_rs: number
  capital: number
}

export type SlotState = 'done' | 'failed' | 'data_unavailable' | 'missed' | 'due' | 'pending' | 'off' | 'running' | 'stopped'

export interface CatchUp {
  eligible: boolean
  slot: string | null
  kind: 'monitor' | 'scan' | null
  running: boolean
  reason: string | null
}
export interface SlotRow {
  slot: string
  kind: 'monitor' | 'scan'
  budget: number
  core_only: boolean
  state: SlotState
  runs: Array<{ started_at: string; finished_at: string | null; status: string; detail: unknown }>
  signals: Record<string, number>
  entered: number
  detail: string | null
}

export interface SlotClock {
  mode: 'running' | 'problem' | 'countdown' | 'completed' |   'idle' | 'off' | 'stopped'
    stopped_at?: string | null
  slot: string | null
  kind: 'monitor' | 'scan' | null
  server_epoch: number
  next: { slot: string; kind: 'monitor' | 'scan'; date: string; today: boolean; epoch: number } | null
  target_epoch: number | null
  seconds_left: number | null
  elapsed_seconds: number | null
  run_seconds: number | null
  state: 'done' | 'failed' | 'data_unavailable' | 'missed' | null
  qualifying: number | null
  entered: number | null
  starting: boolean
  window_minutes: number
}

export interface TodayView {
  date: string
  trading_day: boolean
  phase: Phase
  slots: SlotRow[]
  used: number
  cap: number
  uncapped?: boolean
  entries: Trade[]
  exits: Trade[]
  realised_pnl_rs: number
  open_positions: number
  cutoff: string
  catch_up: CatchUp | null
  slot_clock: SlotClock | null
}

export type SignalStatus = 'taken' | 'waiting' | 'rejected' | 'blocked' | 'duplicate' | 'overflow_shadow' | 'order_failed'
export interface SignalRow {
  id: number
  scan_date: string
  scan_time: string | null
  ticker: string
  horizon_label: string | null
  direction: string | null
  patterns: string | null
  confidence: string | null
  predicted_win_rate: number | null
  entry_price: number | null
  core_pattern: boolean
  status: SignalStatus
  reasons: string[]
}

export interface SignalsView {
  date: string | null
  dates: string[]
  signals: SignalRow[]
  counts: Partial<Record<SignalStatus, number>>
}

export interface Stats {
  trades: number
  wins: number
  losses: number
  win_rate: number | null
  profit_factor: number | null
  avg_return_pct: number | null
  avg_win_pct: number | null
  avg_loss_pct: number | null
  net_pnl_rs: number
  best_rs: number | null
  worst_rs: number | null
  max_drawdown_rs: number
  max_drawdown_pct: number
}

export interface GroupRow {
  group: string
  trades: number
  wins: number
  win_rate_pct: number | null
  profit_factor: number | null
  avg_return_pct: number | null
  net_pnl_rs: number
}

export interface DailyRow {
  exit_date: string
  trades_closed: number
  wins: number
  net_return_pct_sum: number
  net_pnl_rs: number
  cumulative_pnl_rs: number
}

export type Scope = 'prod' | 'paper' | 'live' | 'legacy' | 'all'

export interface ShadowStats {
  trades: number
  win_rate: number | null
  profit_factor: number | null
  avg_return_pct: number | null
}

export interface PerformanceView {
  scope: Scope
  from: string | null
  to: string | null
  stats: Stats
  stats_incl_manual: Stats
  manual_exits: Stats
  daily: DailyRow[]
  by_pattern: GroupRow[]
  by_sector: GroupRow[]
  by_horizon: GroupRow[]
  by_scan_time: GroupRow[]
  by_month: GroupRow[]
  by_exit_reason: GroupRow[]
  by_weekday: GroupRow[]
  by_mode: GroupRow[]
  shadow: { all: ShadowStats; prod_horizons: ShadowStats }
}

export interface GateCriterion {
  key: string
  label: string
  value: number | null
  target: number
  pass: boolean
  details?: string[]
}

export interface GateView {
  window_start: string | null
  today: string
  days_elapsed: number
  stats: Stats
  criteria: GateCriterion[]
  verdict: 'NO_DATA' | 'IN_PROGRESS' | 'FAIL' | 'PASS'
  mode: Mode
  rolling_pf: number | null
  rolling_n: number
}

export type NotificationKind =
  | 'trade_entered'
  | 'trade_exited'
  | 'sl_exit'
  | 'kill_switch'
  | 'login_needed'
  | 'bot_ready'
  | 'run_failure'
  | 'daily_summary'
  | 'weekly_report'
  | 'test'

export interface NotificationRow {
  id: number
  ts: string
  kind: NotificationKind
  title: string
  body: string
  url: string | null
}

export interface AlertsView {
  notifications: NotificationRow[]
  unread: number
  read_upto: number
  engine_alerts: string[]
}

export interface NotificationPrefs {
  categories: Record<string, boolean>
  labels: Record<string, string>
}

export interface DeviceRow {
  id: string
  label: string
  created_at: string
  last_seen: string
  push_enabled: boolean
}

export type BrokerState = 'logged_in' | 'logged_out' | 'not_configured'
export interface BrokersView {
  fyers: { state: BrokerState; expires_daily?: string; [k: string]: unknown }
  kite: { state: BrokerState; [k: string]: unknown }
}

export interface SettingsView {
  mode: Mode
  capital: number
  strategy: {
    name: string
    horizons: string[]
    min_confidence: string
    core_patterns: string[]
    blocked_patterns: string[]
    blocked_sectors: string[]
  }
  sizing: { core: number; reduced: number; ramp: number; ramp_trades: number; max_trades_per_day: number; uncapped?: boolean }
  schedule: {
    monitor: string
    slots: Record<string, number>
    final: string
    core_only_before: string
    entry_cutoff: string
    gap_exit_pct: number
  }
  kill_switch: { rolling_n: number; min_pf: number; min_trades: number; max_dd_pct: number; manual_stop: boolean }
  gate: { min_trades: number; min_pf: number; min_days: number }
  brokers: BrokersView
  push_enabled: boolean
  devices: DeviceRow[]
  current_device: string
  auth_required: boolean
}
