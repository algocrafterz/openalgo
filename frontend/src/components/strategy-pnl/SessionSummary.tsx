import type { StrategyDailyPerformance } from '@/api/strategyPnl'
import { MetricCard } from '@/components/strategy-pnl/MetricCard'
import {
  chargesHint,
  chargesLabel,
  estimateNoteText,
  estSuffix,
  fmtR,
  netLabel,
  preliminaryText,
  rCoverage,
  slippageHint,
} from '@/lib/strategyPnlView'

const dash = '—'
const num = (v: number | null | undefined) => (v == null ? dash : v.toFixed(2))

/** The summary cards for one trading session. */
export function SessionSummary({
  daily,
  formatCurrency,
}: {
  daily: StrategyDailyPerformance
  formatCurrency: (value: number) => string
}) {
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3">
      <MetricCard
        label={netLabel(daily)}
        value={
          daily.net_after_costs == null
            ? '—'
            : `${formatCurrency(daily.net_after_costs)}${estSuffix(daily)}`
        }
        positive={(daily.net_after_costs ?? 0) > 0}
        negative={(daily.net_after_costs ?? 0) < 0}
        hint={chargesHint(daily, formatCurrency)}
      />
      <MetricCard
        label="Gross P&L (before charges)"
        value={formatCurrency(daily.net_profit ?? 0)}
        positive={(daily.net_profit ?? 0) > 0}
        negative={(daily.net_profit ?? 0) < 0}
      />
      <MetricCard
        label="Entry slippage"
        value={daily.entry_slippage == null ? '—' : formatCurrency(daily.entry_slippage)}
        hint={
          daily.entry_slippage_bps == null
            ? slippageHint(daily)
            : `${daily.entry_slippage_bps.toFixed(1)} bps, ${slippageHint(daily)}`
        }
      />
      <MetricCard
        label="Wins / Losses"
        value={`${daily.winning_trades ?? 0} / ${daily.losing_trades ?? 0}`}
        hint={`${daily.trades_count ?? 0} trades, ${(daily.win_rate ?? 0).toFixed(0)}% win`}
      />
      <MetricCard
        label="Total R (before charges)"
        value={fmtR(daily.total_r)}
        positive={(daily.total_r ?? 0) > 0}
        negative={(daily.total_r ?? 0) < 0}
        hint={rCoverage(daily)}
      />
      <MetricCard
        label="Avg win (before charges)"
        value={formatCurrency(daily.avg_win ?? 0)}
        hint="per winning trade"
      />
      <MetricCard
        label="Avg loss (before charges)"
        value={formatCurrency(daily.avg_loss ?? 0)}
        hint="per losing trade"
      />
      <MetricCard
        label={chargesLabel(daily)}
        value={
          daily.est_costs == null ? dash : `${formatCurrency(daily.est_costs)}${estSuffix(daily)}`
        }
      />
      <MetricCard
        label="Win rate (net)"
        value={daily.net_win_rate == null ? dash : `${daily.net_win_rate.toFixed(1)}%`}
        hint={`${daily.net_trades ?? 0} of ${daily.trades_count ?? 0} trades with a charge`}
      />
      <MetricCard
        label="Profit factor (net)"
        value={num(daily.insights?.net_profit_factor)}
        hint="after charges"
      />
      <MetricCard
        label="Net per trade (expectancy)"
        value={
          daily.expectancy == null ? dash : `${formatCurrency(daily.expectancy)}${estSuffix(daily)}`
        }
        hint={
          daily.expectancy == null ? (daily.expectancy_unavailable_reason ?? undefined) : undefined
        }
      />
      <MetricCard
        label="Max drawdown (net, Rs)"
        value={daily.max_drawdown == null ? dash : formatCurrency(Math.abs(daily.max_drawdown))}
        hint={
          daily.max_drawdown == null
            ? (daily.max_drawdown_unavailable_reason ?? undefined)
            : 'by day'
        }
      />
      <MetricCard
        label="Sharpe (net), preliminary"
        value={
          preliminaryText(
            daily.sharpe_preliminary,
            daily.preliminary_label,
            daily.sharpe_preliminary_reason
          ).value
        }
        hint={
          preliminaryText(
            daily.sharpe_preliminary,
            daily.preliminary_label,
            daily.sharpe_preliminary_reason
          ).hint
        }
      />
      <MetricCard
        label="Sortino (net), preliminary"
        value={
          preliminaryText(
            daily.sortino_preliminary,
            daily.preliminary_label,
            daily.sortino_preliminary_reason
          ).value
        }
        hint={
          preliminaryText(
            daily.sortino_preliminary,
            daily.preliminary_label,
            daily.sortino_preliminary_reason
          ).hint
        }
      />
      <MetricCard
        label="Edge check t-stat, preliminary"
        value={
          preliminaryText(
            daily.t_stat_preliminary,
            daily.edge_preliminary_label,
            daily.edge_preliminary_reason
          ).value
        }
        hint={
          preliminaryText(
            daily.t_stat_preliminary,
            daily.edge_preliminary_label,
            daily.edge_preliminary_reason
          ).hint
        }
      />
      {daily.charges_estimate_note && (
        <p
          className="col-span-full text-xs text-muted-foreground"
          data-testid="session-estimate-note"
        >
          {estimateNoteText(daily.charges_estimate_note)}
        </p>
      )}
    </div>
  )
}
