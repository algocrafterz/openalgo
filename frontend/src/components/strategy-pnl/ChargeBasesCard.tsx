import type { ChargeBasesFields } from '@/api/strategyPnl'
import { Card, CardContent } from '@/components/ui/card'
import { chargeBasisRows, pnlClass } from '@/lib/strategyPnlView'
import { cn } from '@/lib/utils'

const dash = '—'

/**
 * Charges, net P&L and win rate after charges under both bases, from the same fills.
 * Renders nothing when the scope has no fill-derived leg.
 */
export function ChargeBasesTable({
  bases,
  formatCurrency,
  title,
}: {
  bases: ChargeBasesFields | null | undefined
  formatCurrency: (value: number) => string
  title?: string
}) {
  const rows = chargeBasisRows(bases)
  if (!rows) return null
  return (
    <div className="overflow-x-auto" data-testid="charge-bases">
      <table className="w-full text-sm">
        <caption className="text-left text-xs text-muted-foreground pb-1">
          {title ?? 'Net P&L under two charge bases'}
          {bases?.bases_gross != null && `, gross ${formatCurrency(bases.bases_gross)}`}
        </caption>
        <thead>
          <tr className="text-xs text-muted-foreground">
            <th className="text-left font-normal pr-4">Charge basis</th>
            <th className="text-right font-normal px-2">Charges</th>
            <th className="text-right font-normal px-2">Net P&amp;L</th>
            <th className="text-right font-normal pl-2">Win rate (net)</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key} data-testid={`charge-basis-${r.key}`}>
              <td className="pr-4" title={r.hint}>
                {r.label}
              </td>
              <td className="text-right font-mono px-2">
                {r.charges == null ? dash : formatCurrency(r.charges)}
              </td>
              <td className={cn('text-right font-mono px-2', pnlClass(r.net ?? 0))}>
                {r.net == null ? dash : formatCurrency(r.net)}
              </td>
              <td className="text-right font-mono pl-2">
                {r.winRate == null ? dash : `${r.winRate.toFixed(1)}%`}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** The two-row summary as a card, for the Performance page. */
export function ChargeBasesCard({
  bases,
  formatCurrency,
}: {
  bases: ChargeBasesFields | null | undefined
  formatCurrency: (value: number) => string
}) {
  if (!chargeBasisRows(bases)) return null
  return (
    <Card>
      <CardContent className="py-4">
        <ChargeBasesTable
          bases={bases}
          formatCurrency={formatCurrency}
          title="Net P&L under two charge bases, same fills. The sections below use the strict basis."
        />
      </CardContent>
    </Card>
  )
}
