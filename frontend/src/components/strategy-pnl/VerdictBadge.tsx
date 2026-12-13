import type { StrategyVerdict, VerdictState } from '@/api/strategyPnl'
import { exclusionText, sampleText } from '@/lib/strategyPnlView'
import { cn } from '@/lib/utils'

const STATE_CLASS: Record<VerdictState, string> = {
  not_assessed: 'bg-muted text-muted-foreground',
  preliminary: 'bg-amber-500/15 text-amber-700 dark:text-amber-400',
  positive: 'bg-green-500/15 text-green-700 dark:text-green-400',
  negative: 'bg-red-500/15 text-red-700 dark:text-red-400',
  no_clear_edge: 'bg-muted text-foreground',
}

/** The strategy's single verdict. The rule is in services/performance_verdict.py. */
export function verdictRule(v: StrategyVerdict): string {
  const rule = `Based on net results after charges. Needs ${v.min_trades} assessed trades over ${v.min_sessions} sessions (after the trades left out below) before it says positive or negative; below that it stays Preliminary. Positive or negative only when the edge check supports it; otherwise No clear edge.`
  const left = exclusionText(v.excluded)
  return left ? `${rule} ${left}` : rule
}

/** The verdict word with its sample (trades and sessions) beside it. */
export function VerdictBadge({
  verdict,
  showSample = true,
}: {
  verdict: StrategyVerdict | null | undefined
  showSample?: boolean
}) {
  if (!verdict) return <span className="text-muted-foreground">—</span>
  return (
    <span className="inline-flex flex-col items-end gap-0.5">
      <span
        className={cn(
          'rounded px-1.5 py-0.5 text-xs font-medium whitespace-nowrap',
          STATE_CLASS[verdict.state]
        )}
        title={verdictRule(verdict)}
      >
        {verdict.label}
      </span>
      {showSample && (
        <span className="text-[11px] text-muted-foreground whitespace-nowrap">
          {sampleText(verdict)}
        </span>
      )}
    </span>
  )
}
