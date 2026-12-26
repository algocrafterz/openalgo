import type { StrategyDailyPerformance } from '@/api/strategyPnl'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { pnlClass, preliminaryText } from '@/lib/strategyPnlView'
import { cn } from '@/lib/utils'

function Stat({ label, value, className }: { label: string; value: string; className?: string }) {
  return (
    <div>
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className={cn('text-xl font-bold font-mono mt-1', className)}>{value}</div>
    </div>
  )
}

/** Small-sample statistics: same arithmetic, separately labelled, never a verdict. */
export function PreliminaryEdge({
  daily,
  formatCurrency,
}: {
  daily: StrategyDailyPerformance
  formatCurrency: (value: number) => string
}) {
  const label = daily.edge_preliminary_label
  const reason = daily.edge_preliminary_reason
  const range = (v: [number, number] | null | undefined) =>
    v ? `${formatCurrency(v[0])} to ${formatCurrency(v[1])}` : '—'
  const t = preliminaryText(daily.t_stat_preliminary, label, reason)
  const dayT = preliminaryText(daily.day_t_stat_preliminary, label, reason)
  return (
    <div className="rounded-md border border-dashed p-3 space-y-2" data-testid="edge-preliminary">
      <div className="text-xs font-medium text-muted-foreground">
        {label ?? 'Preliminary, not evidence of an edge'}
      </div>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-4">
        <Stat
          label="Net per trade (preliminary)"
          value={
            daily.expectancy_preliminary == null
              ? '—'
              : formatCurrency(daily.expectancy_preliminary)
          }
          className={pnlClass(daily.expectancy_preliminary ?? 0)}
        />
        <Stat
          label="90% range (preliminary)"
          value={range(daily.expectancy_ci90_preliminary)}
          className="text-base"
        />
        <Stat
          label="95% range (preliminary)"
          value={range(daily.expectancy_ci95_preliminary)}
          className="text-base"
        />
        <Stat label="t-stat, trades (preliminary)" value={t.value} />
        <Stat
          label={`t-stat, ${daily.edge_preliminary_days ?? 0} days (preliminary)`}
          value={dayT.value}
        />
      </div>
      {(t.hint || reason) && (
        <p className="text-xs text-muted-foreground">
          {reason ? `Some figures are not available: ${reason}. ` : ''}These use the same formulas
          as the edge check but on a sample below its minimum, so they can swing widely. They are
          not evidence of an edge.
        </p>
      )}
    </div>
  )
}

/** Is the average result per trade, after charges, more than luck? */
export function EdgeCheckCard({
  daily,
  formatCurrency,
}: {
  daily: StrategyDailyPerformance
  formatCurrency: (value: number) => string
}) {
  const n = daily.edge_trades ?? 0
  const ci = daily.expectancy_ci95
  const ci90 = daily.expectancy_ci90
  const boot = daily.bootstrap_ci95
  const range = (v: [number, number] | null | undefined) =>
    v ? `${formatCurrency(v[0])} to ${formatCurrency(v[1])}` : '—'
  const total = daily.edge_trades_total ?? n
  return (
    <Card>
      <CardHeader>
        <CardTitle>Edge check (statistics)</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-4">
          <Stat
            label={`Net per assessed trade (${n} of ${total})`}
            value={daily.net_expectancy == null ? '—' : formatCurrency(daily.net_expectancy)}
            className={pnlClass(daily.net_expectancy ?? 0)}
          />
          <Stat label="90% range" value={range(ci90)} className="text-base" />
          <Stat label="95% range" value={range(ci)} className="text-base" />
          <Stat
            label="t-stat (trades)"
            value={daily.t_stat == null ? '—' : daily.t_stat.toFixed(2)}
          />
          <Stat
            label={`t-stat (${daily.edge_days ?? 0} days)`}
            value={daily.day_t_stat == null ? '—' : daily.day_t_stat.toFixed(2)}
          />
        </div>
        {daily.edge_verdict === 'insufficient_sample' && (
          <PreliminaryEdge daily={daily} formatCurrency={formatCurrency} />
        )}
        <p className="text-xs text-muted-foreground">
          A t-stat above 2 means the average is unlikely to be luck; below -2 means the average is
          unlikely to be a bad run. The ranges treat every trade as independent. Resampling whole
          trading days gives {range(boot)} at 95%
          {daily.bootstrap_p_nonpositive == null
            ? ''
            : `, and ${(daily.bootstrap_p_nonpositive * 100).toFixed(1)}% of resamples averaged zero or less`}
          . Based on the {n} assessed trades after charges
          {total > n
            ? ` of ${total}: trades with an unknown charge and trades in incomplete or policy-allocated sessions are left out, so this differs from the net per trade of the whole period`
            : ''}
          . Trades on the same day move together, so a positive edge needs at least 30 trades over
          10 trading days, with both t-stats at 2 or above and the resampled 95% range above zero.
          This card gives the statistics only; the verdict is the one shown at the top of the page.
        </p>
      </CardContent>
    </Card>
  )
}
