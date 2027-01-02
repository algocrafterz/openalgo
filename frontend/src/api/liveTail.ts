import { webClient } from './client'

export interface LiveTailBlock {
  code: string
  message: string
}

export interface LiveTailOrderRow {
  id: number
  signal_id: string
  symbol: string
  side: string
  qty: number
  price: number | null
  mode: string
  status: string
  order_id: string | null
  broker_status: string | null
  refusal_reason: string | null
  created_at: string
  kind?: string
  filled_qty?: number | null
}

export type ChipCode =
  | 'OK'
  | 'CHANGED'
  | 'NO_STOP'
  | 'CLOSED'
  | 'ENTRY_PENDING'
  | 'STOP_TRIGGERED'
  | 'NO_FILL'

export interface BrokerStop {
  order_id: string
  type: string
  trigger: number | null
  price: number | null
  qty: number
  left: number
  status: string
}

/** Read-only broker truth for one live entry (order book + trade book + position book). */
export interface LiveTailPosition {
  signal_id: string
  symbol: string
  side: string
  chip: ChipCode
  chip_label: string
  detail: string
  warning: string | null
  changed_in_broker: boolean
  no_stop_banner: boolean
  banner_text: string | null
  entry_status: string | null
  entry_qty: number
  filled: number
  avg_price: number | null
  exit_qty: number
  avg_exit: number | null
  open_qty: number
  net_qty: number
  recorded_qty: number
  ltp: number | null
  realised: number
  open_pnl: number
  exit_reason: string | null
  closed: boolean
  unknown: boolean
  page_sl: { order_id: string; trigger: number; qty: number; broker_status: string | null } | null
  stops: BrokerStop[]
}

export interface LiveTailDay {
  realised: number
  open: number
  total: number
  loss: number
  limit: number | null
  limit_is_default: boolean
  limit_basis: string
  capital_start: number | null
  remaining: number | null
  breached: boolean
  unknown: boolean
  orders_today: number
  max_orders: number
  from_snapshot?: boolean
}

export interface GradeReason {
  code: string
  text: string
  points: number
}

export interface PaperOutcome {
  status: string
  reason: string | null
  closed: boolean
  entry_fill?: number | null
  qty?: number | null
  exit_fill?: number | null
  exit_time?: string | null
  exit_reason?: string | null
  pnl?: number | null
  r?: number | null
  slippage_r?: number | null
}

export interface TradeLogRow {
  id: number
  day: string
  symbol: string
  side: string
  tpo: string | null
  grade: string | null
  grade_snapshot_hash?: string | null
  grade_config_version?: string | null
  size_mult: number | null
  mode: string
  planned_entry: number | null
  planned_sl: number | null
  planned_tp1: number | null
  limit_price: number | null
  qty: number | null
  fill_qty: number | null
  fill_price: number | null
  exit_price: number | null
  exit_time: string | null
  exit_reason: string | null
  realised_pnl: number | null
  realised_r: number | null
  slippage: number | null
  slippage_r: number | null
  risk_rupees: number | null
  capital: number | null
  entry_order_id: string | null
  sl_order_id: string | null
  exit_order_id: string | null
  signal_id: string
  status: string
  param_hash: string | null
}

export interface LiveTailSignal {
  signal_id: string
  symbol: string
  action: 'BUY' | 'SELL'
  tail_side: string
  tpo: string | null
  decision: string
  reason: string | null
  seen_at: string | null
  plan: { entry: number | null; sl: number | null; tp1: number | null }
  context?: { opening: string | null; day_type: string | null }
  shadow?: {
    mae_r?: number | null
    mfe_r?: number | null
    close_r?: number | null
    first_touch?: string | null
  }
  paper: PaperOutcome | null
  ltp: number | null
  limit_price: number | null
  qty: number
  qty_full: number
  qty_if_override?: number
  capital: number | null
  risk_pct?: number
  risk_budget?: number | null
  sl_distance?: number | null
  qty_by_risk?: number | null
  qty_limited_by?: string | null
  risk_rupees: number | null
  reward_rupees_tp1: number | null
  r_multiple: number | null
  margin_required: number | null
  position_value?: number | null
  drift_r: number | null
  drift_flag: boolean
  /** FROZEN at emit time; null only while the engine decision is still provisional (deferred). */
  grade: 'A' | 'B' | 'C' | null
  grade_score: number
  grade_reasons: GradeReason[]
  grade_evidence: string
  grade_override: boolean
  grade_pending?: boolean
  grade_frozen?: boolean
  grade_emitted_at?: string | null
  grade_computed_at?: string | null
  grade_after_the_fact?: boolean
  grade_snapshot_hash?: string | null
  grade_config_version?: string | null
  /** Live context chips. They never change the grade. */
  warnings?: { code: string; text: string }[]
  size_mult: number
  size_mult_if_override?: number
  placeable: boolean
  placeable_if_override?: boolean
  view_only: boolean
  block_reasons: LiveTailBlock[]
  live_order?: LiveTailOrderRow | null
  position?: LiveTailPosition | null
  orders?: LiveTailOrderRow[]
  trade?: (TradeLogRow & { status: string }) | null
}

export interface ParamItem {
  key: string
  label: string
  group: string
  value: string
  note: string
  prev: string | null
  changed: boolean
}

export interface ParamChange {
  key: string
  label: string
  from: string
  to: string
}

export interface ParamsBlock {
  day: string
  source: 'recorded' | 'git' | 'not_recorded'
  source_label: string
  hash: string | null
  taken_at: string | null
  items: ParamItem[]
  summary: string
  prev_day: string | null
  prev_source: string | null
  prev_hash: string | null
  changed_count: number
  changes: ParamChange[]
  intraday: { taken_at: string; hash: string; changes: ParamChange[] }[]
  first_recorded_at: string | null
}

export interface LiveTailData {
  day: string
  today: string
  view_only: boolean
  now: string
  state: {
    mode: 'DRY_RUN' | 'LIVE'
    dry_run: boolean
    forced_dry_run: boolean
    market_open: boolean
    token_ok: boolean | null
    funds_available: number | null
    capital: number | null
    risk_pct: number
    risk_per_trade: number | null
    day: LiveTailDay
    blocks: LiveTailBlock[]
    limits: {
      max_qty: number
      max_order_value: number
      max_orders_per_day: number
      sl_limit_buffer_pct: number
      max_entry_adverse_r: number | null
    }
  }
  notes: string[]
  signals: LiveTailSignal[]
  orders: LiveTailOrderRow[]
  params: ParamsBlock | null
}

export interface PlaceResult {
  status: string
  code: string
  message: string
  no_stop_at_broker?: boolean
  protection?: { placed?: boolean; sl_qty?: number; message?: string }
}

export type SettingKey =
  | 'risk_pct'
  | 'max_qty'
  | 'max_order_value'
  | 'daily_loss_limit'
  | 'max_orders_per_day'

export interface SettingsAuditRow {
  id: number
  ts: string
  username: string | null
  key: string
  old_value: string | null
  new_value: string | null
  note: string | null
}

export interface LiveTailSettings {
  mode: 'DRY_RUN' | 'LIVE'
  stored_mode: 'DRY_RUN' | 'LIVE'
  forced_dry_run: boolean
  effective: Record<SettingKey, number | null>
  defaults: Record<SettingKey, number | null>
  stored: Partial<Record<SettingKey, string>>
  bounds: Record<SettingKey, [number, number]>
  grade_config_version?: string
  grade_config: {
    a_min_score: number
    b_min_score: number
    c_override_mult: number
    size_mult: Record<string, number>
    weights: Record<string, number>
    thresholds: Record<string, number>
  }
  audit: SettingsAuditRow[]
}

export interface PerfBucket {
  key: string
  trades: number
  wins: number
  win_rate: number | null
  pnl: number
  r: number
  avg_r: number | null
}

export interface PerfResult {
  from: string
  to: string
  preset: string
  include_dry_run: boolean
  empty: boolean
  counts: { open: number; no_fill: number; unknown_pnl: number; dry_run_excluded: number }
  trades: number
  wins: number
  losses: number
  win_rate: number | null
  total_pnl: number
  total_r: number
  avg_r: number | null
  profit_factor: number | null
  gross_profit: number
  gross_loss: number
  max_drawdown: number
  max_drawdown_r: number
  best: { symbol: string; day: string; pnl: number; r: number } | null
  worst: { symbol: string; day: string; pnl: number; r: number } | null
  avg_slippage_r: number | null
  avg_slippage_rupees: number | null
  by_grade: PerfBucket[]
  by_tpo: PerfBucket[]
  by_side: PerfBucket[]
  by_hour: PerfBucket[]
  by_param_version: PerfBucket[]
  days: { day: string; trades: number; pnl: number; r: number; equity: number; equity_r: number }[]
  trade_log: TradeLogRow[]
  paper_compare: {
    label: string
    matched: number
    live_closed: number
    live_total_r: number | null
    paper_total_r: number | null
    pairs: { day: string; symbol: string; live_r: number; paper_r: number; grade: string | null }[]
  }
}

export interface PerfQuery {
  preset: 'today' | '7d' | '30d' | 'custom'
  start?: string
  end?: string
  includeDry: boolean
}

function errorMessage(error: unknown, fallback: string): string {
  const e = error as { response?: { data?: { message?: string } } }
  return e.response?.data?.message ?? fallback
}

function perfParams(q: PerfQuery): Record<string, string> {
  const p: Record<string, string> = { preset: q.preset }
  if (q.preset === 'custom' && q.start && q.end) {
    p.start = q.start
    p.end = q.end
  }
  if (q.includeDry) p.include_dry = '1'
  return p
}

export const liveTailApi = {
  get: async (day?: string): Promise<LiveTailData> => {
    try {
      const res = await webClient.get<{ data?: LiveTailData }>('/api/ops/live-tail/signals', {
        params: day ? { day } : undefined,
      })
      if (!res.data.data) throw new Error('empty')
      return res.data.data
    } catch (error) {
      throw new Error(errorMessage(error, 'The tail signals could not be loaded.'))
    }
  },
  place: async (
    signalId: string,
    key: string,
    expectedQty: number,
    gradeOverride: boolean
  ): Promise<PlaceResult> => {
    try {
      const res = await webClient.post<PlaceResult>('/api/ops/live-tail/place', {
        signal_id: signalId,
        idempotency_key: key,
        expected_qty: expectedQty,
        grade_override: gradeOverride,
      })
      return res.data
    } catch (error) {
      throw new Error(errorMessage(error, 'The order request failed. Check the order book.'))
    }
  },
  settings: async (): Promise<LiveTailSettings> => {
    try {
      const res = await webClient.get<{ data: LiveTailSettings }>('/api/ops/live-tail/settings')
      return res.data.data
    } catch (error) {
      throw new Error(errorMessage(error, 'The settings could not be loaded.'))
    }
  },
  saveSettings: async (body: Partial<Record<SettingKey, number | null | 'default'>>) => {
    try {
      const res = await webClient.post<PlaceResult & { settings: LiveTailSettings }>(
        '/api/ops/live-tail/settings',
        body
      )
      return res.data
    } catch (error) {
      throw new Error(errorMessage(error, 'The settings could not be saved.'))
    }
  },
  setMode: async (mode: 'DRY_RUN' | 'LIVE', confirm: string) => {
    try {
      const res = await webClient.post<PlaceResult>('/api/ops/live-tail/mode', { mode, confirm })
      return res.data
    } catch (error) {
      throw new Error(errorMessage(error, 'The mode could not be changed.'))
    }
  },
  performance: async (q: PerfQuery): Promise<PerfResult> => {
    try {
      const res = await webClient.get<{ data: PerfResult }>('/api/ops/live-tail/performance', {
        params: perfParams(q),
      })
      return res.data.data
    } catch (error) {
      throw new Error(errorMessage(error, 'Performance could not be loaded.'))
    }
  },
  csvUrl: (q: PerfQuery): string =>
    `/api/ops/live-tail/performance.csv?${new URLSearchParams(perfParams(q)).toString()}`,
}
