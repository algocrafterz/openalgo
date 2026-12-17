import type { ModeComparison, ModeSide } from '@/api/strategyPnl'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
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

function SideCells({
  side,
  empty,
  money,
}: {
  side: ModeSide | null
  empty: string
  money: (value: number) => string
}) {
  if (!side) {
    return (
      <TableCell colSpan={4} className="text-center text-xs text-muted-foreground">
        {empty}
      </TableCell>
    )
  }
  const cell = (v: number | null) => (v == null ? dash : money(v))
  return (
    <>
      <TableCell className={cn('text-right font-mono', pnlClass(side.net_pnl ?? 0))}>
        {cell(side.net_pnl)}
      </TableCell>
      <TableCell className={cn('text-right font-mono', pnlClass(side.net_per_trade ?? 0))}>
        {cell(side.net_per_trade)}
      </TableCell>
      <TableCell className="text-right font-mono">{cell(side.charges_per_trade)}</TableCell>
      <TableCell className="text-right font-mono">
        {side.trades}
        {side.net_trades < side.trades && (
          <span className="text-xs text-muted-foreground">
            {' '}
            (charges known for {side.net_trades})
          </span>
        )}
      </TableCell>
    </>
  )
}

/** Sandbox and Live side by side per strategy. Each mode is read on its own, never pooled. */
export function ModeComparisonCard({
  data,
  formatCurrency: money,
}: {
  data: ModeComparison | undefined
  formatCurrency: (value: number) => string
}) {
  if (!data || data.rows.length === 0) return null
  const live = data.rows.map((r) => r.live).filter((s): s is ModeSide => s !== null)
  const slipTrades = live.reduce((n, s) => n + s.slippage_covered, 0)
  const slipTotal = live.reduce((n, s) => n + s.slippage_total, 0)
  const slipSum = live.reduce((n, s) => n + (s.slippage_per_trade ?? 0) * s.slippage_covered, 0)
  return (
    <Card>
      <CardHeader>
        <CardTitle>Sandbox versus Live</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead rowSpan={2}>Strategy</TableHead>
              <TableHead colSpan={4} className="text-center">
                Sandbox ({data.sandbox_trades} trades)
              </TableHead>
              <TableHead colSpan={4} className="text-center">
                Live ({data.live_trades} trades)
              </TableHead>
            </TableRow>
            <TableRow>
              {['sandbox', 'live'].flatMap((m) =>
                ['Net P&L', 'Net per trade', 'Charges per trade', 'Trades'].map((h) => (
                  <TableHead key={`${m}-${h}`} className="text-right">
                    {h}
                  </TableHead>
                ))
              )}
            </TableRow>
          </TableHeader>
          <TableBody>
            {data.rows.map((r) => (
              <TableRow key={r.strategy}>
                <TableCell className="font-medium">{r.strategy}</TableCell>
                <SideCells side={r.sandbox} empty="No Sandbox trades yet" money={money} />
                <SideCells side={r.live} empty="No Live trades yet" money={money} />
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {data.live_trades === 0 ? (
          <p className="text-sm text-muted-foreground">
            No Live trades yet. Live entry slippage against the alert appears here once a strategy
            has closed a Live trade.
          </p>
        ) : slipTrades === 0 ? (
          <p className="text-sm text-muted-foreground">
            Live entry slippage is not available: none of the {slipTotal} Live trades could be
            matched to an alert with a stop price.
          </p>
        ) : (
          <p className="text-sm">
            Live entry slippage against the alert:{' '}
            <span className="font-mono font-medium">{money(slipSum / slipTrades)}</span> per trade
            on average, measured on {slipTrades} of {slipTotal} Live trades. Positive means the fill
            was worse than the alert.
          </p>
        )}
        <p className="text-xs text-muted-foreground">
          Net and charge figures are shown only when every trade's charge is known; a dash means a
          charge is unknown for some trades, never a zero. Sandbox and Live are never combined.
        </p>
      </CardContent>
    </Card>
  )
}
