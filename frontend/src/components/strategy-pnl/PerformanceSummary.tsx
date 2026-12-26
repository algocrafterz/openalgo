import type { StrategyDailyPerformance } from '@/api/strategyPnl'
import { MetricCard } from '@/components/strategy-pnl/MetricCard'
import { VerdictBadge, verdictRule } from '@/components/strategy-pnl/VerdictBadge'
import { Card, CardContent } from '@/components/ui/card'
import {
  chargesHint,
  chargesLabel,
  estSuffix,
  fmtR,
  knownChargesWord,
  netLabel,
  preliminaryText,
  rCoverage,
} from '@/lib/strategyPnlView'

type Money = (value: number) => string

const dash = '—'
const num = (v: number | null | undefined) => (v == null ? dash : v.toFixed(2))

export function calmarWithheldText(daily: {
  calmar_sessions?: number
  calmar_sessions_required?: number
  calmar_unavailable_reason?: string | null
}): string | undefined {
  const sessions = daily.calmar_sessions
  const required = daily.calmar_sessions_required
  if (sessions != null && required != null && sessions < required) {
    return `Calmar withheld: ${sessions} of ${required} sessions`
  }
  return daily.calmar_unavailable_reason ?? undefined
}

/** Coverage for the net profit factor: it is computed over trades with a known charge only. */
function pfHint(daily: StrategyDailyPerformance): string {
  const c = daily.insights?.cost_coverage
  if (!c || c.costed >= c.total) return 'after charges'
  return `after charges, ${c.costed} of ${c.total} trades with ${knownChargesWord(daily)} charges`
}

/** ", 288 of 2532 trades with recorded charges" when only some trades have a net result. */
function coverageSuffix(daily: StrategyDailyPerformance): string {
  const c = daily.insights?.cost_coverage
  if (!c || c.costed >= c.total) return ''
  return `, ${c.costed} of ${c.total} trades with ${knownChargesWord(daily)} charges`
}

function SectionTitle({ children }: { children: string }) {
  return <h2 className="text-sm font-semibold text-muted-foreground pt-2">{children}</h2>
}

/** Section 1: is it making money after charges. */
export function ProfitabilitySection({
  daily,
  formatCurrency: money,
}: {
  daily: StrategyDailyPerformance
  formatCurrency: Money
}) {
  const verdict = daily.verdict ?? daily.insights?.verdict
  const net = daily.net_after_costs
  return (
    <div className="space-y-3">
      <SectionTitle>1. Net profitability</SectionTitle>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
        <MetricCard
          label={netLabel(daily)}
          value={net == null ? dash : `${money(net)}${estSuffix(daily)}`}
          positive={(net ?? 0) > 0}
          negative={(net ?? 0) < 0}
          hint={
            net == null
              ? `a charge is unknown for some trades; gross (before charges) ${money(daily.net_profit ?? 0)}`
              : `before charges ${money(daily.net_profit ?? 0)}`
          }
        />
        <MetricCard
          label="Net per trade (expectancy)"
          value={daily.expectancy == null ? dash : money(daily.expectancy)}
          positive={(daily.expectancy ?? 0) > 0}
          negative={(daily.expectancy ?? 0) < 0}
          hint={
            daily.expectancy == null
              ? (daily.expectancy_unavailable_reason ?? undefined)
              : `${daily.expectancy_trades ?? 0} of ${daily.expectancy_trades_total ?? 0} trades with ${knownChargesWord(daily)} charges`
          }
        />
        <MetricCard
          label="Profit factor (net)"
          value={num(daily.insights?.net_profit_factor)}
          hint={pfHint(daily)}
        />
        <MetricCard
          label="Trades"
          value={String(daily.trades_count ?? 0)}
          hint={
            daily.insights?.verdict
              ? `${daily.insights.verdict.sessions} traded sessions of assessed trades`
              : undefined
          }
        />
        <Card>
          <CardContent className="py-4">
            <div className="text-xs text-muted-foreground">Verdict</div>
            <div className="mt-1 flex justify-end sm:justify-start">
              <VerdictBadge verdict={verdict} />
            </div>
            {verdict && (
              <div className="text-[11px] text-muted-foreground mt-1">{verdictRule(verdict)}</div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  )
}

/** Section 2: how deep it fell, in rupees only. */
export function RiskSection({
  daily,
  formatCurrency: money,
}: {
  daily: StrategyDailyPerformance
  formatCurrency: Money
}) {
  const d = daily.insights?.drawdown
  const streaks = daily.insights?.streaks
  const showRecovery = (daily.net_after_costs ?? 0) > 0 && daily.recovery_factor != null
  return (
    <div className="space-y-3">
      <SectionTitle>2. Net drawdown and risk</SectionTitle>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
        <MetricCard
          label="Max drawdown (net, Rs)"
          value={daily.max_drawdown == null ? dash : money(Math.abs(daily.max_drawdown))}
          hint={
            daily.max_drawdown == null
              ? (daily.max_drawdown_unavailable_reason ?? undefined)
              : `by day, ${daily.max_drawdown_trades ?? 0} of ${daily.max_drawdown_trades_total ?? 0} trades with ${knownChargesWord(daily)} charges`
          }
          negative={daily.max_drawdown != null && daily.max_drawdown < 0}
        />
        <MetricCard
          label="Calmar (net)"
          value={num(daily.calmar_ratio)}
          hint={
            daily.calmar_ratio == null
              ? calmarWithheldText(daily)
              : `${daily.calmar_sessions ?? 0} sessions`
          }
        />
        {daily.calmar_ratio == null && (
          <MetricCard
            label="Calmar (net), preliminary"
            value={
              preliminaryText(
                daily.calmar_ratio_preliminary,
                daily.calmar_preliminary_label,
                calmarWithheldText(daily)
              ).value
            }
            hint={
              preliminaryText(
                daily.calmar_ratio_preliminary,
                daily.calmar_preliminary_label,
                calmarWithheldText(daily)
              ).hint
            }
          />
        )}
        {d?.drawdown_duration_sessions != null && daily.max_drawdown != null && (
          <MetricCard
            label="Drawdown length"
            value={`${d.drawdown_duration_sessions} sessions`}
            hint={d.drawdown_recovered === false ? 'not yet recovered' : undefined}
          />
        )}
        {streaks && (
          <MetricCard
            label="Longest losing run"
            value={`${streaks.max_consecutive_losses} trades`}
            hint={`average run ${num(streaks.avg_losing_streak)}${coverageSuffix(daily)}`}
          />
        )}
        {showRecovery && (
          <MetricCard
            label="Recovery factor"
            value={num(daily.recovery_factor)}
            hint="net profit over max drawdown"
          />
        )}
      </div>
      <p className="text-xs text-muted-foreground">
        Drawdown is the largest fall in daily net P&amp;L from the running peak, starting from zero,
        in rupees. No percentage is shown because no capital allocation is stored per strategy.
      </p>
    </div>
  )
}

/** Section 3: quality of the trades behind the result. */
export function QualitySection({ daily }: { daily: StrategyDailyPerformance }) {
  return (
    <div className="space-y-3">
      <SectionTitle>3. Trade quality and expectancy</SectionTitle>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
        <MetricCard
          label="Win rate (net)"
          value={daily.net_win_rate == null ? dash : `${daily.net_win_rate.toFixed(1)}%`}
          hint={`${daily.net_trades ?? 0} of ${daily.trades_count ?? 0} trades with ${knownChargesWord(daily)} charges`}
        />
        <MetricCard
          label="Expectancy (R, after charges)"
          value={fmtR(daily.expectancy_net_r)}
          positive={(daily.expectancy_net_r ?? 0) > 0}
          negative={(daily.expectancy_net_r ?? 0) < 0}
          hint={`${rCoverage(daily) ?? ''}, before charges ${fmtR(daily.expectancy_r)}`}
        />
      </div>
    </div>
  )
}

/** Section 5: how much of the gross edge the charges take. */
export function ChargesImpactSection({
  daily,
  formatCurrency: money,
}: {
  daily: StrategyDailyPerformance
  formatCurrency: Money
}) {
  return (
    <div className="space-y-3">
      <SectionTitle>5. Charges impact</SectionTitle>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
        <MetricCard
          label="Gross per trade (before charges)"
          value={daily.gross_per_trade == null ? dash : money(daily.gross_per_trade)}
          hint={`${daily.trades_count ?? 0} trades`}
        />
        <MetricCard
          label={`${chargesLabel(daily)} per trade`}
          value={daily.avg_charge_per_trade == null ? dash : money(daily.avg_charge_per_trade)}
          hint={chargesHint(daily, money)}
        />
        <MetricCard
          label="Charges of turnover"
          value={
            daily.charges_pct_of_turnover == null
              ? dash
              : `${daily.charges_pct_of_turnover.toFixed(3)}%`
          }
          hint={daily.turnover == null ? undefined : `turnover ${money(daily.turnover)}`}
        />
      </div>
    </div>
  )
}
