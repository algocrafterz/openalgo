import type { StrategyComparisonRow } from '@/api/strategyPnl'
import { VerdictBadge } from '@/components/strategy-pnl/VerdictBadge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  basisFromCounts,
  type ChargesBasisFields,
  chargesLabel,
  netLabel,
  pnlClass,
} from '@/lib/strategyPnlView'
import { cn } from '@/lib/utils'

const dash = '—'

/** The nine columns of the strategy comparison, in order. */
export const COMPARISON_COLUMNS = [
  'Strategy',
  'Verdict',
  'Net P&L',
  'Net per trade',
  'Win rate (net)',
  'Profit factor (net)',
  'Max drawdown (net, Rs, by day)',
  'Gross vs charges per trade',
  'Trades',
] as const

/** One basis for the whole table: the shared one, or a mix with the leg counts. */
export function tableBasis(rows: StrategyComparisonRow[]): ChargesBasisFields {
  const sum = (pick: (r: StrategyComparisonRow) => number | undefined) =>
    rows.reduce((n, r) => n + (pick(r) ?? 0), 0)
  const recorded = sum((r) => r.charges_recorded_legs)
  const unknown = sum((r) => r.charges_unknown_legs)
  return basisFromCounts(recorded, sum((r) => r.charges_total_legs) - recorded - unknown, unknown)
}

export function StrategyComparisonTable({
  rows,
  selected,
  onSelect,
  formatCurrency: money,
}: {
  rows: StrategyComparisonRow[]
  selected: string | null
  onSelect: (strategy: string) => void
  formatCurrency: (value: number) => string
}) {
  const basis = tableBasis(rows)
  const withheld = rows.filter((r) => r.charges_known === false).length
  return (
    <>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Strategy</TableHead>
            <TableHead className="text-right">Verdict</TableHead>
            <TableHead className="text-right" title={netLabel(basis)}>
              Net P&amp;L
            </TableHead>
            <TableHead
              className="text-right"
              title="Net P&L divided by every trade in the row; a dash when a charge is unknown"
            >
              Net per trade
            </TableHead>
            <TableHead className="text-right">Win rate (net)</TableHead>
            <TableHead className="text-right">Profit factor (net)</TableHead>
            <TableHead
              className="text-right"
              title="Largest fall of the cumulative daily net P&L from its peak, in rupees, as a positive figure"
            >
              Max drawdown (net, Rs, by day)
            </TableHead>
            <TableHead className="text-right" title={chargesLabel(basis)}>
              Gross vs charges per trade
            </TableHead>
            <TableHead className="text-right">Trades</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => (
            <TableRow
              key={row.strategy}
              className={cn('cursor-pointer', selected === row.strategy && 'bg-muted/50')}
              onClick={() => onSelect(row.strategy)}
            >
              <TableCell className="font-medium">{row.strategy}</TableCell>
              <TableCell className="text-right">
                <VerdictBadge verdict={row.verdict} />
              </TableCell>
              <TableCell className={cn('text-right font-mono', pnlClass(row.net_after_costs ?? 0))}>
                {row.net_after_costs == null ? dash : money(row.net_after_costs)}
              </TableCell>
              <TableCell className={cn('text-right font-mono', pnlClass(row.net_per_trade ?? 0))}>
                {row.net_per_trade == null ? dash : money(row.net_per_trade)}
              </TableCell>
              <TableCell className="text-right font-mono">
                {row.net_win_rate == null ? dash : `${row.net_win_rate.toFixed(1)}%`}
              </TableCell>
              <TableCell className="text-right font-mono">
                {row.net_profit_factor == null ? dash : row.net_profit_factor.toFixed(2)}
              </TableCell>
              {/* A positive magnitude in Rs; red only for a real fall, never for 0.00. */}
              <TableCell
                className={cn(
                  'text-right font-mono',
                  row.max_drawdown != null && row.max_drawdown < 0 && 'text-red-600'
                )}
              >
                {row.max_drawdown == null ? dash : money(Math.abs(row.max_drawdown))}
              </TableCell>
              <TableCell className="text-right font-mono text-xs">
                {row.gross_per_trade == null ? dash : money(row.gross_per_trade)}
                <span className="text-muted-foreground"> vs </span>
                {row.charges_per_trade == null ? dash : money(row.charges_per_trade)}
              </TableCell>
              <TableCell className="text-right font-mono">{row.trades_count}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {withheld > 0 && (
        <p className="text-xs text-muted-foreground py-2">
          A dash in a net column means a charge is unknown for some of that strategy&apos;s trades,
          so its net figures are withheld ({withheld} of {rows.length} strategies). It is never a
          zero.
        </p>
      )}
    </>
  )
}
