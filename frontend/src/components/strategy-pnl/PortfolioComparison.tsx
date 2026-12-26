import type { StrategyComparisonResponse } from '@/api/strategyPnl'
import { VerdictBadge } from '@/components/strategy-pnl/VerdictBadge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { pnlClass } from '@/lib/strategyPnlView'
import { cn } from '@/lib/utils'

const dash = '—'

/** Why a net figure shows a dash: the charge of some trades is not known. */
export const NET_WITHHELD = 'Net withheld: a charge is unknown for some trades.'

/** Does combining the strategies help? Combined results, correlation and drawdown with and without each. */
export function PortfolioComparison({
  data,
  formatCurrency: money,
}: {
  data: StrategyComparisonResponse
  formatCurrency: (value: number) => string
}) {
  const p = data.portfolio
  const corr = data.correlation
  const contribution = data.contribution ?? []
  if (!p) return null
  const netKnown = p.net != null
  return (
    <div className="space-y-4 py-4 border-t mt-2">
      <div className="text-sm font-medium">Combined portfolio</div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Net P&amp;L</TableHead>
            <TableHead className="text-right">Net PF</TableHead>
            <TableHead className="text-right">Max drawdown (net)</TableHead>
            <TableHead className="text-right">Verdict</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          <TableRow>
            <TableCell
              className={cn('font-mono', p.net != null && pnlClass(p.net))}
              title={p.net == null ? NET_WITHHELD : undefined}
            >
              {p.net == null ? dash : `${money(p.net)}${p.charges_include_estimate ? ' est.' : ''}`}
            </TableCell>
            <TableCell className="text-right font-mono">
              {p.net_profit_factor?.toFixed(2) ?? dash}
            </TableCell>
            <TableCell className="text-right font-mono">
              {p.max_drawdown == null ? dash : money(Math.abs(p.max_drawdown))}
            </TableCell>
            <TableCell className="text-right">
              <VerdictBadge verdict={p.verdict} />
            </TableCell>
          </TableRow>
        </TableBody>
      </Table>
      {!netKnown && (
        <p className="text-xs text-muted-foreground">
          {NET_WITHHELD} Charges are known for {p.net_trades ?? 0} of {p.trades ?? 0} trades, so the
          net P&amp;L, net profit factor and net drawdown are not shown.
          {p.gross != null && ` Gross (before charges): ${money(p.gross)}.`}
        </p>
      )}
      {contribution.length > 1 && (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Strategy</TableHead>
              <TableHead className="text-right">Net P&amp;L</TableHead>
              <TableHead className="text-right">Share of profit</TableHead>
              <TableHead className="text-right">Portfolio drawdown with it</TableHead>
              <TableHead className="text-right">Portfolio drawdown without it</TableHead>
              <TableHead className="text-right">Effect on drawdown</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {contribution.map((c) => (
              <TableRow key={c.strategy}>
                <TableCell>{c.strategy}</TableCell>
                <TableCell
                  className={cn('text-right font-mono', c.net != null && pnlClass(c.net))}
                  title={c.net == null ? NET_WITHHELD : undefined}
                >
                  {c.net == null ? dash : money(c.net)}
                </TableCell>
                <TableCell className="text-right font-mono">
                  {c.share_of_net_pct == null ? dash : `${c.share_of_net_pct.toFixed(1)}%`}
                </TableCell>
                <TableCell className="text-right font-mono">
                  {c.portfolio_dd_with == null ? dash : money(Math.abs(c.portfolio_dd_with))}
                </TableCell>
                <TableCell className="text-right font-mono">
                  {c.portfolio_dd_without == null ? dash : money(Math.abs(c.portfolio_dd_without))}
                </TableCell>
                <TableCell className="text-right text-xs">
                  {c.drawdown_change == null
                    ? dash
                    : c.drawdown_change > 0
                      ? `Smaller by ${money(c.drawdown_change)}`
                      : c.drawdown_change < 0
                        ? `Larger by ${money(Math.abs(c.drawdown_change))}`
                        : 'No change'}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {corr && corr.strategies.length > 1 && (
        <div className="space-y-1">
          <div className="text-sm font-medium">
            Correlation of daily results
            {!corr.matrix.some((row, i) => row.some((v, j) => i !== j && v != null)) &&
              corr.matrix_preliminary &&
              ` (${corr.correlation_preliminary_label})`}
          </div>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead />
                {corr.strategies.map((n) => (
                  <TableHead key={n} className="text-right">
                    {n}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {corr.strategies.map((n, i) => (
                <TableRow key={n}>
                  <TableCell>{n}</TableCell>
                  {corr.matrix[i].map((v, j) => {
                    const shown = v ?? corr.matrix_preliminary?.[i]?.[j] ?? null
                    return (
                      <TableCell
                        key={corr.strategies[j]}
                        className="text-right font-mono"
                        title={
                          v == null && shown != null
                            ? (corr.correlation_preliminary_label ?? undefined)
                            : i !== j && shown == null
                              ? (corr.correlation_preliminary_reason ?? undefined)
                              : undefined
                        }
                      >
                        {shown === null ? dash : shown.toFixed(2)}
                        {v == null && shown != null ? '*' : ''}
                      </TableCell>
                    )
                  })}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        Net figures are after charges and are shown only where every trade's charge is known; a dash
        means a charge is unknown, never a zero. Correlation needs at least 20 trading sessions and
        every charge known, and with few sessions it moves a lot; a low number now does not show the
        strategies will keep hedging each other. A figure marked * is preliminary: the same
        calculation on fewer than 20 sessions (at least 3), not evidence that the strategies hedge
        each other.
      </p>
    </div>
  )
}
