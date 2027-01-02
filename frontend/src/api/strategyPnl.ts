import { type StrategyFilter, strategyFilterParams } from '@/lib/strategyFilter'
import { webClient } from './client'

export interface DataHealthMismatch {
  symbol: string
  exchange: string
  product: string
  book_quantity: number
  broker_quantity: number
  strategies: string[]
}

/** Fill-derived paper source only (server flag STRATEGY_PNL_FILL_ACCOUNTING); absent otherwise. */
export interface DataQualityException {
  kind: string
  session: string
  symbol: string
  detail: string
  headline: string
  pnl_headline?: number | null
  pnl_alternative?: number | null
  pnl_alternative_combined?: number | null
  category?: string | null
  order_ids: string[]
  exec_ids?: string[]
}

export interface DataQualitySession {
  session: string
  reliability: 'tag-verified' | 'single-holder' | 'policy-allocated' | 'incomplete-or-integrity'
  reasons: string[]
  in_default_window: boolean
  quarantine?: string | null
  gross: number
  pnl_tag_verified: number
  pnl_single_holder: number
  pnl_policy_allocated: number
  legs: number
  executions_complete: boolean
  attribution_basis: string
  unresolved_count: number
  unresolved_rupees: number
  fills: number
  unknown_charge_fills: number
  /** Fills priced with the typical estimate: any fill with a recorded charge not above 0
   * (including deliberately zero Sandbox charges), when the estimate view is on. */
  estimated_charge_fills?: number
  /** Charges of legs that have one; includes estimated amounts when the estimate view is on. */
  known_charges: number
  net: number | null
  charges_note: string | null
}

export interface DataQualityStrategy {
  strategy: string
  session_counts: Record<DataQualitySession['reliability'], number>
  sessions_total: number
  /** What sessions_total counts: strategy sessions with fills, assessed or not. */
  sessions_definition?: string
  fully_reliable_sessions: number
  outside_default_window_sessions: number
  gross: number
  pnl_tag_verified: number
  pnl_single_holder: number
  pnl_policy_allocated: number
  incomplete_sessions: string[]
  unresolved: { count: number; rupees: number }
  policy_allocation: { rupees: number; legs: number; share_of_legs: number; label: string }
  integrity_exceptions: DataQualityException[]
  charges: {
    basis: string
    fills: number
    unknown_fills: number
    unknown_share: number
    estimated_fills?: number
    estimated_charges?: number
    estimate_note?: string | null
    /** Includes estimated amounts when the estimate view is on (see estimated_charges). */
    known_charges: number
    net: number | null
    net_note: string | null
  }
  sessions: DataQualitySession[]
}

export interface DataQuality {
  source: 'fill-derived'
  mode: 'analyze'
  start?: string
  end?: string
  rule_version?: string
  default_evaluation_start?: string
  excluded?: string
  error?: string
  strategies: DataQualityStrategy[]
}

export interface DataHealth {
  status: 'ok' | 'stale' | 'unverified'
  warnings: string[]
  mismatches: DataHealthMismatch[]
  recovered_fills: number
  last_reconciled_at: string | null
  feed_connected: boolean
}

export interface StrategyLeg {
  symbol: string
  exchange: string
  product: string
  quantity: number
  average_price: number
  ltp: number | null
  realized: number
  today_realized: number
  unrealized: number
}

export interface StrategyPnl {
  strategy: string
  /** Both charge bases for today's closed legs; absent unless the Sandbox ledger is the source. */
  charge_bases?: ChargeBasesFields | null
  realized: number
  today_realized: number
  unrealized: number
  total: number
  today_total: number
  open_quantity: number
  unpriced_legs: number
  legs: StrategyLeg[]
}

export interface LastSession {
  date: string
  strategies: Record<string, number>
  total: number
  trades_count: number
}

export interface StrategyPnlResponse {
  status: 'success' | 'error'
  mode?: 'live' | 'analyze'
  strategies?: StrategyPnl[]
  count?: number
  message?: string
  data_health?: DataHealth
  data_quality?: DataQuality
  last_session?: LastSession | null
  charge_bases?: ChargeBasesFields | null
}

export type PerformancePeriod = '1d' | '7d' | '15d' | '30d' | '90d' | 'ytd' | 'all' | 'custom'

/** Inclusive YYYY-MM-DD bounds, used only with the 'custom' period. */
export interface DateRange {
  start: string
  end: string
}

/** A strategy filter, or one strategy name (or null for all) as older callers pass it. */
export type StrategySelection = string | null | StrategyFilter

const NOTHING_SELECTED = 'Select at least one strategy.'

/** True when the selection is a filter the user cleared on purpose: never a whole-portfolio request. */
function isNoneSelection(selection?: StrategySelection): boolean {
  return typeof selection === 'object' && selection !== null && selection.none === true
}

function periodParams(
  period: PerformancePeriod,
  range?: DateRange,
  selection?: StrategySelection
): URLSearchParams {
  const params = new URLSearchParams({ period })
  if (selection) {
    const filter = typeof selection === 'string' ? { include: [selection], exclude: [] } : selection
    for (const [key, value] of strategyFilterParams(filter)) params.append(key, value)
  }
  if (period === 'custom' && range) {
    params.set('start', range.start)
    params.set('end', range.end)
  }
  return params
}

export interface DailyPnlPoint {
  date: string
  pnl: number
}

/** Net P&L of one day; null when a charge on that day is unknown (never 0 for that). */
export interface NetDailyPnlPoint {
  date: string
  pnl: number | null
}

export interface EquityPoint {
  date: string
  value: number
}

export type EdgeVerdict =
  | 'insufficient_sample'
  | 'positive_supported'
  | 'positive_inconclusive'
  | 'negative'
  | 'inconclusive'

export type Grade = 'poor' | 'acceptable' | 'good' | 'excellent'

export type ValidationState =
  | 'not_enough_data'
  | 'not_encouraging'
  | 'preliminary'
  | 'under_validation'
  | 'validated'

export interface ValidationCheck {
  id: string
  dimension: 'performance' | 'statistical' | 'robustness' | 'execution'
  label: string
  status: 'pass' | 'fail' | 'pending' | 'not_assessed'
  detail: string
  needed_for: 'preliminary' | 'under_validation' | 'validated'
}

export interface ValidationStatus {
  status: ValidationState
  label: string
  summary: string
  next_level: 'preliminary' | 'under_validation' | 'validated' | null
  next_level_label: string | null
  dimensions: Record<string, 'pass' | 'fail' | 'pending' | 'not_assessed'>
  checks: ValidationCheck[]
  failed: string[]
  waiting: string[]
  blocking: string[]
  passed_count: number
  total_count: number
  mode: string | null
}

export interface StrategyConcentration {
  trades: number
  net: number
  share_of_net_pct: number | null
  best_day_net: number
  best_day_share_of_own_pct: number | null
  net_ex_best_day: number
  net_ex_portfolio_best_day: number
}

export interface ConcentrationStats {
  traded_days: number
  trades: number
  net?: number
  best_day?: number
  worst_day?: number
  mean_daily?: number
  median_daily?: number
  profitable_days?: number
  profitable_days_pct?: number | null
  avg_winning_day?: number | null
  avg_losing_day?: number | null
  net_ex_best_day?: number
  net_ex_best_five_days?: number | null
  top1_days_share_pct?: number | null
  top3_days_share_pct?: number | null
  top5_days_share_pct?: number | null
  top10pct_trades?: number
  top10pct_trades_share_of_net_pct?: number | null
  best_day_date?: string
  by_strategy?: Record<string, StrategyConcentration>
}

export interface NetDrawdown {
  basis: string
  net: number
  capital_base: number
  return_on_capital_pct: number
  max_drawdown: number
  max_drawdown_pct: number
  recovery_factor: number | null
  drawdown_peak_date?: string | null
  drawdown_trough_date?: string
  drawdown_duration_sessions?: number
  drawdown_recovered?: boolean
  calmar_ratio: number | null
  /** Same formula below the 60-session gate; shown only with calmar_preliminary_label. */
  calmar_ratio_preliminary?: number | null
  calmar_preliminary_label?: string | null
  max_drawdown_trade_sequence: number
  recovery_factor_trade_sequence: number | null
}

export interface BucketRow {
  label: string | number
  trades: number
  win_rate: number | null
  net: number
  profit_factor: number | null
  expectancy: number
  expectancy_r: number | null
  r_trades: number
}

export interface RollingPoint {
  n: number
  date: string
  exp20: number | null
  pf50: number | null
}

export interface SlippageBlock {
  trades: number
  net: number
  adverse_total: number
  favourable_total: number
  adverse_trades: number
  favourable_trades: number
  net_bps: number | null
  adverse_bps: number | null
}

export interface GradeMetric {
  metric_value: number | null
  grade: Grade | null
  reason: string | null
}

export interface GradingReport {
  metrics: Record<string, GradeMetric>
  overall: Grade | null
  /** Weakest return metric when the risk metrics cannot yet be graded; not a proven edge. */
  preliminary: Grade | null
  assessment: 'validated' | 'preliminary' | 'none'
  overall_note: string | null
  sample: { trades: number; sessions: number; sessions_definition?: string }
}

export interface PerformanceInsights {
  /** The one verdict, net of charges, with its sample. */
  verdict?: StrategyVerdict
  /** Trades with a known charge, and all trades; insights use only the former. */
  cost_coverage?: { costed: number; total: number }
  validation: ValidationStatus
  concentration: ConcentrationStats
  drawdown: NetDrawdown
  streaks: {
    max_consecutive_losses: number
    avg_losing_streak: number | null
    losing_streaks: number
  }
  gross_profit_factor: number | null
  net_profit_factor: number | null
  grading: GradingReport
  deployment: {
    avg_daily_peak_deployed: number | null
    max_deployed: number | null
    deployment_days: number
    deployment_excluded: number
    deployment_basis: string
  }
  rolling: {
    combined: RollingPoint[]
    by_strategy: Record<string, RollingPoint[]>
    expectancy_window: number
    pf_window: number
  }
  monthly: {
    month: string
    /** Trades with a known charge; trades_total counts every trade of the month. */
    trades: number
    trades_total?: number
    traded_days: number
    /** Null when a trade of the month has an unknown charge. */
    net: number | null
    win_rate: number | null
    profit_factor: number | null
    profitable_days_pct: number | null
  }[]
  entry_quality: {
    by_hour: BucketRow[]
    by_weekday: BucketRow[]
    by_direction: BucketRow[]
    by_session_part: BucketRow[]
    entry_excluded: number
    first_hour_ends: string
  }
  slippage: Partial<SlippageBlock> & {
    covered: number
    total: number
    basis: string
    by_strategy: Record<string, SlippageBlock>
    by_symbol: (SlippageBlock & { symbol: string })[]
  }
}

export interface ExcursionBlock {
  trades: number
  r_trades: number
  avg_mfe_r: number | null
  avg_mae_r: number | null
  mfe_r_quartiles: number[] | null
  mfe_capture_pct: number | null
  winners_avg_mae_r: number | null
  losers_avg_mae_r: number | null
  mae_reached_stop_pct: number | null
  reached_meaningful_mfe: number
  gave_back_pct: number | null
}

export interface ExcursionReport extends ExcursionBlock {
  total: number
  covered: number
  excluded_flagged: number
  meaningful_mfe_r: number
  basis: string
  by_strategy: Record<string, ExcursionBlock>
}

export interface ExcursionResponse {
  status: 'success' | 'error'
  excursions: ExcursionReport | null
  message?: string
}

/** One strategy's single verdict: net of charges, with the sample behind it. */
export type VerdictState =
  | 'not_assessed'
  | 'preliminary'
  | 'positive'
  | 'negative'
  | 'no_clear_edge'

/** What the verdict left out: unknown charges, and incomplete or policy-allocated sessions. */
export interface VerdictExclusions {
  unknown_charge_trades: number
  incomplete_session_trades: number
  policy_allocated_session_trades: number
  incomplete_sessions: number
  policy_allocated_sessions: number
}

export interface StrategyVerdict {
  state: VerdictState
  label: string
  /** Trades the verdict judged (known charge, complete and not policy-allocated sessions). */
  trades: number
  trades_total: number
  /** Distinct trade dates of the assessed trades (sessions_definition). */
  sessions: number
  sessions_definition?: string
  min_trades: number
  min_sessions: number
  /** The edge check over the same trades; Positive and Negative need its support. */
  edge_verdict?: EdgeVerdict | null
  excluded?: VerdictExclusions | null
}

/** Where the charges behind a figure come from. partial: some legs recorded, some unknown. */
export type ChargesBasis =
  | 'recorded'
  | 'estimated'
  | 'estimated_typical'
  | 'mixed'
  | 'partial'
  | 'unknown'

/** Leg counts and estimate range behind a net figure; see the est. label on every such figure. */
export interface ChargesEstimateFields {
  /** Legs whose charge is the recorded Sandbox debit (exact). */
  charges_exact_legs?: number
  /** Legs with no recorded charge, priced at typical Sandbox rates (est.). */
  charges_typical_estimate_legs?: number
  /** True when any leg behind the figure is a typical-rate estimate. */
  charges_include_estimate?: boolean
  charges_estimate_first_date?: string | null
  charges_estimate_last_date?: string | null
}

/**
 * Both charge bases over the same fill-derived legs. Flattrade is the dated-schedule estimate
 * with zero brokerage (unconfirmed); strict is the Sandbox rate card (0.1% brokerage per order,
 * capped at Rs 20). All values are null when no leg is fill-derived or a leg could not be priced.
 */
export interface ChargeBasesFields {
  bases_legs?: number
  /** Gross P&L of the legs behind both bases (identical for both). */
  bases_gross?: number | null
  charges_flattrade_estimate?: number | null
  net_flattrade_estimate?: number | null
  net_win_rate_flattrade_estimate?: number | null
  charges_sandbox_strict?: number | null
  net_sandbox_strict?: number | null
  net_win_rate_sandbox_strict?: number | null
}

/** Page-level note: which dates rest on typical Sandbox charge rates. */
export interface ChargesEstimateNote {
  legs: number
  total_legs: number
  exact_legs: number
  unknown_legs: number
  first_date: string | null
  last_date: string | null
  text: string
}

/** Small-sample values, shown only with their label (sample size, not evidence of an edge). */
export interface PreliminaryRatioFields {
  sharpe_preliminary?: number | null
  sortino_preliminary?: number | null
  sharpe_preliminary_reason?: string | null
  sortino_preliminary_reason?: string | null
  preliminary_sessions?: number
  preliminary_label?: string | null
  calmar_ratio_preliminary?: number | null
  calmar_preliminary_label?: string | null
}

export interface PreliminaryEdgeFields {
  expectancy_preliminary?: number | null
  t_stat_preliminary?: number | null
  day_t_stat_preliminary?: number | null
  expectancy_ci90_preliminary?: [number, number] | null
  expectancy_ci95_preliminary?: [number, number] | null
  edge_preliminary_trades?: number
  edge_preliminary_days?: number | null
  edge_preliminary_reason?: string | null
  edge_preliminary_label?: string | null
}

export interface StrategyDailyPerformance
  extends ChargesEstimateFields,
    ChargeBasesFields,
    PreliminaryRatioFields,
    PreliminaryEdgeFields {
  /** Present when any net figure rests on typical-rate charge estimates. */
  charges_estimate_note?: ChargesEstimateNote | null
  status: 'success' | 'error'
  mode?: 'live' | 'analyze'
  strategy?: string | null
  period?: PerformancePeriod
  /** Strategies that contributed trades in the window, sorted. */
  included?: string[]
  /** The exclude list as requested, sorted. */
  excluded?: string[]
  message?: string
  data_health?: DataHealth
  data_quality?: DataQuality
  start_date?: string
  end_date?: string
  trades_count?: number
  winning_trades?: number
  losing_trades?: number
  win_rate?: number
  gross_profit?: number
  gross_loss?: number
  net_profit?: number
  profit_factor?: number | null
  expectancy?: number | null
  expectancy_trades?: number
  expectancy_trades_total?: number
  expectancy_unavailable_reason?: string | null
  avg_win?: number
  avg_loss?: number
  payoff_ratio?: number | null
  sharpe_ratio?: number | null
  sortino_ratio?: number | null
  calmar_ratio?: number | null
  max_drawdown?: number | null
  max_drawdown_unavailable_reason?: string | null
  max_drawdown_trades?: number
  max_drawdown_trades_total?: number
  calmar_sessions?: number
  calmar_sessions_required?: number
  calmar_unavailable_reason?: string | null
  ulcer_index?: number
  recovery_factor?: number | null
  /** Trades with a known net P&L behind recovery_factor, and all trades. */
  recovery_factor_trades?: number
  recovery_factor_trades_total?: number
  best_win_streak?: number
  best_loss_streak?: number
  /** Gross (before charges) best and worst calendar day; null without a trade. */
  best_day?: number | null
  worst_day?: number | null
  best_worst_day_basis?: string
  trading_days?: number
  calendar_days?: number
  daily_pnl?: DailyPnlPoint[]
  equity_curve?: EquityPoint[]
  est_costs?: number | null
  net_after_costs?: number | null
  /** Recorded (Sandbox ledger), estimated (fee schedule), unknown, or a mix, with leg counts. */
  charges_basis?: ChargesBasis
  charges_recorded_legs?: number
  charges_estimated_legs?: number
  charges_unknown_legs?: number
  charges_total_legs?: number
  gross_per_trade?: number | null
  /** Win rate over trades with a known charge (net), and how many that is. */
  net_win_rate?: number | null
  net_trades?: number
  /** Sharpe and Sortino use trades with a known charge only. */
  ratio_trades?: number
  ratio_trades_total?: number
  /** Net P&L per calendar day on the dates of daily_pnl; null on a day with an unknown charge. */
  daily_pnl_net?: NetDailyPnlPoint[]
  /** The same series on the Flattrade (zero brokerage) estimate; the charts stay on the strict basis. */
  daily_pnl_net_flattrade_estimate?: NetDailyPnlPoint[]
  equity_curve_net_flattrade_estimate?: EquityPoint[]
  verdict?: StrategyVerdict
  edge_trades_total?: number
  /** Charges as a percent of gross P&L (winners less losers); null unless gross P&L > 0. */
  charges_pct_of_gross?: number | null
  /** Gross traded value (entry plus exit) the charges were estimated on. */
  turnover?: number
  charges_pct_of_turnover?: number | null
  avg_charge_per_trade?: number | null
  by_broker?: BrokerCharges[]
  /** True when any trade was priced on an assumed fee schedule rather than its broker's own. */
  fee_basis_assumed?: boolean
  expectancy_r?: number | null
  total_r?: number | null
  r_covered?: number
  r_total?: number
  /** Expectancy in R after estimated charges (expectancy_r is before charges). */
  expectancy_net_r?: number | null
  total_net_r?: number | null
  net_r_covered?: number
  /** Trades without an R multiple, counted by reason. */
  r_excluded?: Record<string, number>
  /** Withheld (null) until the range has enough sessions; see ratio_warning. */
  ratio_sessions?: number
  ratio_losing_sessions?: number
  /** Assumed allocated capital behind the daily returns, not measured deployed capital. */
  ratio_capital?: number
  ratio_basis?: string
  ratio_warning?: string | null
  /** Per-trade net (after estimated charges) edge statistics. */
  net_expectancy?: number | null
  net_pnl_std?: number | null
  t_stat?: number | null
  expectancy_ci90?: [number, number] | null
  expectancy_ci95?: [number, number] | null
  /** Day-clustered bootstrap intervals for the per-trade average. */
  bootstrap_ci90?: [number, number] | null
  bootstrap_ci95?: [number, number] | null
  bootstrap_p_nonpositive?: number | null
  bootstrap_resamples?: number | null
  edge_verdict?: EdgeVerdict
  edge_days?: number | null
  day_t_stat?: number | null
  insights?: PerformanceInsights
  edge_trades?: number
  /** Trades whose charge is known; the rest are left out of the edge check. */
  edge_cost_coverage?: number
  /** Measured entry slippage in rupees (fill against signal price); already inside the P&L. */
  entry_slippage?: number | null
  entry_slippage_bps?: number | null
  slippage_covered?: number
  slippage_total?: number
  by_symbol?: SymbolPnl[]
  /** Trades bucketed by EXIT hour (entry time is not recorded). */
  by_hour?: HourPnl[]
  by_weekday?: WeekdayPnl[]
  hold_stats?: HoldStats
  by_entry_hour?: EntryHourPnl[]
  by_hold_bucket?: HoldBucketPnl[]
  /** Cumulative P&L after estimated charges, on the same dates as equity_curve. */
  equity_curve_net?: EquityPoint[]
  equity_net_cost_coverage?: { covered: number; total: number }
  /** Single-day views only: trades with a measured MFE/MAE. */
  excursion_covered?: number
  excursion_total?: number
  trades?: PerformanceTrade[]
}

export interface HourPnl {
  hour: number
  trades: number
  net_pnl: number
  win_rate: number
}

export interface HoldStats {
  avg_min: number | null
  median_min: number | null
  p90_min: number | null
  winners_avg_min: number | null
  losers_avg_min: number | null
  /** Trades with a recorded entry time, out of total. */
  covered: number
  total: number
  /** Trades left out of the holding-time figures because their timestamps are unreliable. */
  excluded?: Record<string, number>
}

export interface EntryHourPnl extends HourPnl {
  avg_hold_min: number | null
}

export interface HoldBucketPnl {
  bucket: string
  trades: number
  net_pnl: number
  win_rate: number
  avg_pnl: number
}

export interface WeekdayPnl {
  weekday: string
  trades: number
  net_pnl: number
  win_rate: number
}

export interface SymbolPnl {
  symbol: string
  trades: number
  net_pnl: number
  win_rate: number
}

/** Estimated charges for the trades one broker placed, priced on that broker's own fees. */
export interface BrokerCharges {
  broker: string
  label: string
  /** True when these rates are a stand-in, not read from the broker's own published page. */
  assumed: boolean
  source: string
  /** Why these charges need a look (assumed rates, or fees read long ago); null when fine. */
  attention?: string | null
  trades: number
  gross: number
  est_costs: number | null
  net_after_costs: number | null
  charges_pct_of_gross: number | null
}

/** One leg under both charge bases (null for a row that is not fill-derived). */
export interface ChargeBasesTradeFields {
  charges_flattrade_estimate?: number | null
  net_flattrade_estimate?: number | null
  charges_sandbox_strict?: number | null
  net_sandbox_strict?: number | null
}

export interface PerformanceTrade extends ChargeBasesTradeFields {
  strategy: string
  broker?: string
  symbol: string
  direction: 'LONG' | 'SHORT'
  closed_quantity: number
  entry_price: number
  exit_price: number
  realized_pnl: number
  closed_at: string | null
  /** ISO, naive IST; null when the entry time was not recorded. */
  opened_at?: string | null
  hold_min?: number | null
  cost: number | null
  /** 'sandbox_recorded' when the charge was recorded by the Sandbox, else priced from a schedule. */
  charges_source?: string | null
  /** Where `cost` came from; unknown means no recorded charge (never estimated, never 0). */
  cost_basis?: 'recorded' | 'estimated' | 'estimated_typical' | 'unknown'
  r_multiple: number | null
  /** Rupees, positive; upper-bound estimate from 1-minute bars (single-day views only). */
  mfe?: number | null
  mae?: number | null
  /** Recorded exit types from the signal engine, e.g. ['SL'] or ['BAD_FILL_CLOSE']; null when not matched. */
  exit_types?: string[] | null
  exit_class?: string | null
  exit_cause?: string | null
  exit_detail?: string | null
  /** The signal's alert price for the entry. */
  signal_price?: number | null
  /** Entry slippage in R; recorded for bad-fill closes only. */
  slippage_r?: number | null
  /** Entry slippage in rupees (fill against signal price), when the signal was matched. */
  entry_slippage?: number | null
}

export interface StrategyComparisonRow
  extends ChargesEstimateFields,
    ChargeBasesFields,
    PreliminaryRatioFields,
    PreliminaryEdgeFields {
  calmar_ratio?: number | null
  calmar_unavailable_reason?: string | null
  strategy: string
  trades_count: number
  win_rate: number
  profit_factor: number | null
  net_profit: number
  expectancy: number | null
  sharpe_ratio: number | null
  sortino_ratio?: number | null
  ratio_warning?: string | null
  max_drawdown: number | null
  best_win_streak: number
  best_loss_streak: number
  avg_hold_min?: number | null
  median_hold_min?: number | null
  est_costs?: number | null
  net_after_costs?: number | null
  charges_pct_of_gross?: number | null
  charges_per_trade?: number | null
  gross_per_trade?: number | null
  net_win_rate?: number | null
  net_trades?: number
  charges_basis?: ChargesBasis
  charges_recorded_legs?: number
  charges_estimated_legs?: number
  charges_unknown_legs?: number
  charges_total_legs?: number
  verdict?: StrategyVerdict
  sessions?: number
  /** Net P&L divided by trades_count; null whenever the net is withheld. */
  net_per_trade?: number | null
  /** False when any trade's charge is unknown: every net figure of the row is then null. */
  charges_known?: boolean
  /** The edge check's mean over the assessed trades (edge_trades of edge_trades_total). */
  net_expectancy?: number | null
  edge_trades?: number
  edge_trades_total?: number
  t_stat?: number | null
  edge_verdict?: EdgeVerdict
  gross_profit_factor?: number | null
  net_profit_factor?: number | null
  expectancy_net_r?: number | null
  return_on_capital_pct?: number | null
  max_drawdown_pct?: number | null
  recovery_factor?: number | null
  top1_day_share_pct?: number | null
  top5_days_share_pct?: number | null
  overall_grade?: Grade | null
  preliminary_grade?: Grade | null
  validation_status?: ValidationState
  validation_label?: string
  validation_summary?: string
  overall_note?: string | null
}

export interface ComparisonPortfolio extends ChargeBasesFields {
  charges_include_estimate?: boolean
  verdict?: StrategyVerdict
  /** Null when any trade's charge is unknown (charges_known false); never a subset or 0. */
  net: number | null
  /** Gross P&L (before charges) of every trade. */
  gross?: number
  charges_known?: boolean
  net_trades?: number
  trades?: number
  net_profit_factor: number | null
  return_on_capital_pct: number
  max_drawdown: number | null
  max_drawdown_pct: number
  recovery_factor: number | null
  overall_grade: Grade | null
  preliminary_grade: Grade | null
  validation_status?: ValidationState
  validation_label?: string
  validation_summary?: string
  overall_note: string | null
}

export interface ContributionRow {
  strategy: string
  /** Null when a charge of this strategy is unknown. */
  net: number | null
  gross?: number
  charges_known?: boolean
  /** The share and drawdown figures are null when any strategy has an unknown charge. */
  share_of_net_pct: number | null
  portfolio_dd_with: number | null
  portfolio_dd_without: number | null
  drawdown_change: number | null
}

/** One strategy in one mode. Net and charge figures are null unless every charge is known. */
export interface ModeSide {
  trades: number
  net_trades: number
  charges_known?: boolean
  net_pnl: number | null
  net_per_trade: number | null
  gross_per_trade: number | null
  charges_per_trade: number | null
  charges_basis: ChargesBasis
  charges_include_estimate?: boolean
  /** Entry fill against the alert price, per trade, over trades whose signal was matched. */
  slippage_per_trade: number | null
  slippage_covered: number
  slippage_total: number
}

export interface ModeComparison {
  rows: { strategy: string; sandbox: ModeSide | null; live: ModeSide | null }[]
  sandbox_trades: number
  live_trades: number
}

export interface StrategyComparisonResponse {
  status: 'success' | 'error'
  mode?: 'live' | 'analyze'
  period?: PerformancePeriod
  start_date?: string
  end_date?: string
  strategies?: StrategyComparisonRow[]
  portfolio?: ComparisonPortfolio | null
  correlation?: {
    strategies: string[]
    matrix: (number | null)[][]
    sessions: number
    /** Same arithmetic from 3 sessions; shown only with its label. */
    matrix_preliminary?: (number | null)[][] | null
    correlation_preliminary_label?: string | null
    correlation_preliminary_reason?: string | null
  } | null
  charges_estimate_note?: ChargesEstimateNote | null
  contribution?: ContributionRow[]
  /** Every strategy with trades, whatever the filter, so an excluded one can be added back. */
  all_strategies?: string[]
  mode_comparison?: ModeComparison
  included?: string[]
  excluded?: string[]
  message?: string
  data_health?: DataHealth
}

async function unwrap<T extends { status: 'success' | 'error'; message?: string }>(
  promise: Promise<{ data: T }>,
  fallbackMessage: string
): Promise<T> {
  try {
    const res = await promise
    return res.data
  } catch (error) {
    // Error responses (400/503/502) are non-2xx, so axios rejects instead of
    // resolving - recover the JSON body the backend still sent.
    const axiosError = error as { response?: { data?: T } }
    if (axiosError.response?.data) {
      return axiosError.response.data
    }
    return { status: 'error', message: fallbackMessage } as T
  }
}

export type EvaluationMode = 'analyze' | 'live' | 'both'
export type EvaluationVerdict = 'Strong' | 'Promising' | 'Mixed' | 'Weak' | 'Not assessed'
export type EvaluationConfidence = 'Not assessed' | 'Low' | 'Limited' | 'Moderate' | 'High'

export interface EvaluationSubInput {
  name: string
  label: string
  points: number
  max: number
  value: number | string | null
  value_text: string | null
  available: boolean
  note: string | null
  unverified?: boolean
}

export interface EvaluationComponent {
  name: 'profitability' | 'risk' | 'consistency' | 'execution' | 'evidence'
  label: string
  points: number
  max: number
  available_points: number
  rescaled: boolean
  status: 'assessed' | 'rescaled' | 'not_assessed'
  sub_inputs: EvaluationSubInput[]
}

export interface EvaluationWindow {
  start: string
  end: string
  label: string
  short: boolean
}

export interface StrategyEvaluation {
  strategy: string
  mode: 'analyze' | 'live'
  mode_label: string
  basis: string
  total: number | null
  verdict: EvaluationVerdict
  /** The verdict the points alone would give; differs from `verdict` when a cap applied. */
  score_verdict: EvaluationVerdict | null
  confidence: EvaluationConfidence
  sample: { trades: number; own_sessions: number; window: EvaluationWindow }
  components: EvaluationComponent[]
  caps: string[]
  cap_codes: string[]
  strengths: string[]
  concerns: string[]
  warnings: string[]
  assessment: string
  inputs: Record<string, unknown>
}

export interface EvaluationModeBlock {
  mode: 'analyze' | 'live'
  mode_label: string
  note: string | null
  strategies: StrategyEvaluation[]
}

export interface EvaluationResponse {
  status: 'success' | 'error'
  message?: string
  mode?: EvaluationMode
  period?: { start: string; end: string; label: string }
  included?: string[]
  excluded?: string[]
  basis?: string
  modes?: { analyze?: EvaluationModeBlock; live?: EvaluationModeBlock }
}

/** Trend and volatility classes of the Market State Analysis, from NIFTY 50 daily bars. */
export type MarketStateDimension = 'trend' | 'volatility'

export interface MarketStateRow {
  /** Class name, or 'Unclassified'. */
  name: string
  trades: number
  /** Wins on gross P&L. */
  wins: number
  win_rate: number | null
  gross_pnl: number | null
  charges_estimated: number | null
  /** Null unless every trade of the row has an estimated charge. */
  net_pnl: number | null
  avg_net_per_trade: number | null
  profit_factor: number | null
  net_coverage: { costed: number; total: number }
  small_sample: boolean
}

export interface MarketStateMethodology {
  benchmark: string
  trend: string
  volatility: string
  attribution: string
  min_bars_trend: number
  min_bars_volatility: number
  max_bar_age_days: number
  small_sample_trades: number
  small_sample_text: string
}

export interface MarketStateDataStatus {
  state: 'ok' | 'no_data'
  bars: number
  dropped_bars: number
  first_bar: string | null
  last_bar: string | null
}

export interface MarketStateUnclassified {
  trades: number
  reasons: Record<string, number>
}

export interface MarketStateResponse {
  status: 'success' | 'error'
  message?: string
  benchmark?: string
  methodology?: MarketStateMethodology
  basis_note?: string
  source?: 'strategy' | 'discretionary'
  mode?: 'live' | 'analyze'
  period?: PerformancePeriod
  start_date?: string
  end_date?: string
  trades_count?: number
  trend?: MarketStateRow[]
  volatility?: MarketStateRow[]
  unclassified?: Record<MarketStateDimension, MarketStateUnclassified>
  data_status?: MarketStateDataStatus
}

export interface TodayMarketState {
  status: 'success' | 'error'
  message?: string
  benchmark?: string
  session_date?: string
  trend?: string | null
  volatility?: string | null
  label_status?: 'classified' | 'partial' | 'unclassified'
  as_of?: string | null
  reason?: string | null
  data_status?: MarketStateDataStatus
}

/** The Discretionary page's own filters, passed through so the card matches the page. */
export interface MarketStateDiscretionaryScope {
  broker?: string
  account?: string
  symbol?: string
  category?: string
}

export const strategyPnlApi = {
  get: async (): Promise<StrategyPnlResponse> => {
    try {
      const res = await webClient.get<StrategyPnlResponse>('/api/strategy-pnl')
      return res.data
    } catch (error) {
      // Error responses (400/503/502) are non-2xx, so axios rejects instead of
      // resolving - recover the JSON body the backend still sent.
      const axiosError = error as { response?: { data?: StrategyPnlResponse } }
      if (axiosError.response?.data) {
        return axiosError.response.data
      }
      return { status: 'error', message: 'Failed to fetch strategy P&L' }
    }
  },

  daily: (
    strategy: StrategySelection,
    period: PerformancePeriod,
    range?: DateRange
  ): Promise<StrategyDailyPerformance> => {
    if (isNoneSelection(strategy)) return Promise.reject(new Error(NOTHING_SELECTED))
    const params = periodParams(period, range, strategy)
    return unwrap(
      webClient.get<StrategyDailyPerformance>(`/api/strategy-pnl/daily?${params.toString()}`),
      'Failed to fetch daily performance'
    )
  },

  compare: (
    period: PerformancePeriod,
    range?: DateRange,
    filter?: StrategyFilter
  ): Promise<StrategyComparisonResponse> => {
    if (isNoneSelection(filter)) return Promise.reject(new Error(NOTHING_SELECTED))
    const params = periodParams(period, range, filter)
    return unwrap(
      webClient.get<StrategyComparisonResponse>(`/api/strategy-pnl/compare?${params.toString()}`),
      'Failed to fetch strategy comparison'
    )
  },

  /**
   * Closed trades grouped by the NIFTY 50 daily market state. The mode is the server's, so
   * it is never sent; the page keeps it in the query key only so a switch refetches.
   */
  marketState: (
    source: 'strategy' | 'discretionary',
    period: PerformancePeriod,
    range?: DateRange,
    filter?: StrategyFilter,
    discretionary?: MarketStateDiscretionaryScope
  ): Promise<MarketStateResponse> => {
    if (source === 'strategy' && isNoneSelection(filter)) {
      return Promise.reject(new Error(NOTHING_SELECTED))
    }
    const params = periodParams(period, range, source === 'strategy' ? filter : undefined)
    params.set('source', source)
    if (source === 'discretionary' && discretionary) {
      for (const key of ['broker', 'account', 'symbol', 'category'] as const) {
        const value = discretionary[key]
        if (value && value !== 'all') params.set(key, value)
      }
    }
    return unwrap(
      webClient.get<MarketStateResponse>(`/api/strategy-pnl/market-state?${params.toString()}`),
      'Could not load the market state analysis. Please try again.'
    )
  },

  /**
   * Strategy Evaluation Score per strategy. The mode is the scorecard's own choice and is always
   * sent, so it never follows the app toggle. Sandbox and Live are scored apart.
   */
  evaluation: (
    mode: EvaluationMode,
    period: PerformancePeriod,
    range?: DateRange,
    filter?: StrategyFilter
  ): Promise<EvaluationResponse> => {
    if (isNoneSelection(filter)) return Promise.reject(new Error(NOTHING_SELECTED))
    const params = periodParams(period, range, filter)
    params.set('mode', mode)
    return unwrap(
      webClient.get<EvaluationResponse>(`/api/strategy-pnl/evaluation?${params.toString()}`),
      'Could not load the strategy scorecard. Please try again.'
    )
  },

  /** The market state that applies to the current session (read-only context). */
  marketStateToday: (): Promise<TodayMarketState> =>
    unwrap(
      webClient.get<TodayMarketState>('/api/strategy-pnl/market-state/today'),
      "Could not load today's market state."
    ),

  excursions: (
    strategy: StrategySelection,
    period: PerformancePeriod,
    range?: DateRange
  ): Promise<ExcursionResponse> => {
    if (isNoneSelection(strategy)) return Promise.reject(new Error(NOTHING_SELECTED))
    const params = periodParams(period, range, strategy)
    return unwrap(
      webClient.get<ExcursionResponse>(`/api/strategy-pnl/daily/excursions?${params.toString()}`),
      'Failed to fetch excursion quality'
    )
  },

  /** Downloads the closed trades of a range as CSV; throws an Error with a trader-readable message. */
  exportTrades: async (
    strategy: StrategySelection,
    period: PerformancePeriod,
    range?: DateRange
  ): Promise<{ blob: Blob; filename: string }> => {
    if (isNoneSelection(strategy)) throw new Error(NOTHING_SELECTED)
    const params = periodParams(period, range, strategy)
    try {
      const res = await webClient.get<Blob>(
        `/api/strategy-pnl/trades/export?${params.toString()}`,
        {
          responseType: 'blob',
        }
      )
      const disposition = String(res.headers['content-disposition'] ?? '')
      const match = /filename="?([^";]+)"?/.exec(disposition)
      return { blob: res.data, filename: match?.[1] ?? 'strategy-trades.csv' }
    } catch (error) {
      throw new Error(await exportErrorMessage(error))
    }
  },

  /** Saved strategy performance reports, newest first. */
  listReports: async (): Promise<StrategyReportFile[]> => {
    const data = await unwrap(
      webClient.get<StrategyReportList>('/api/strategy-pnl/reports'),
      'Could not load the saved reports'
    )
    if (data.status !== 'success') {
      throw new Error(data.message || 'Could not load the saved reports')
    }
    return data.reports
  },
}

interface StrategyReportList {
  status: 'success' | 'error'
  message?: string
  reports: StrategyReportFile[]
}

export interface StrategyReportFile {
  filename: string
  mode: 'paper' | 'live' | 'both'
  date: string
  size: number
}

/** Link to a saved report: shown in a new tab, or sent as a download. */
export function strategyReportUrl(filename: string, download = false): string {
  const base = `/api/strategy-pnl/reports/${encodeURIComponent(filename)}`
  return download ? `${base}?download=1` : base
}

async function exportErrorMessage(error: unknown): Promise<string> {
  const fallback = 'Could not export the trades. Please try again.'
  const data = (error as { response?: { data?: unknown } }).response?.data
  if (data instanceof Blob) {
    try {
      const body = JSON.parse(await data.text()) as { message?: string }
      return body.message || fallback
    } catch {
      return fallback
    }
  }
  return fallback
}
