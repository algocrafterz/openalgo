import { Info } from 'lucide-react'
import type {
  DataQuality,
  DataQualityException,
  DataQualitySession,
  DataQualityStrategy,
} from '@/api/strategyPnl'
import { Alert } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'

const rupees = (v: number) =>
  `Rs ${v.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`

/** Label and badge style per session category. Only incomplete-or-integrity is a failure. */
export const CATEGORY: Record<
  DataQualitySession['reliability'],
  { label: string; variant: 'secondary' | 'outline' | 'destructive' }
> = {
  'tag-verified': { label: 'tag-verified', variant: 'secondary' },
  'single-holder': { label: 'single-holder rule', variant: 'outline' },
  'policy-allocated': { label: 'policy-allocated (not proven)', variant: 'outline' },
  'incomplete-or-integrity': { label: 'incomplete / integrity', variant: 'destructive' },
}

/**
 * "12 sessions with fills: 8 tag-verified, 4 policy-allocated (not proven)" - zero categories
 * omitted. Every strategy session with a fill counts, assessed or not, so this can be larger than
 * the verdict's traded sessions, which count only the dates of assessed trades.
 */
export function sessionSummary(s: DataQualityStrategy): string {
  const parts = (Object.keys(CATEGORY) as DataQualitySession['reliability'][])
    .filter((c) => s.session_counts[c] > 0)
    .map((c) => `${s.session_counts[c]} ${CATEGORY[c].label}`)
  return `${s.sessions_total} session${s.sessions_total === 1 ? '' : 's'} with fills: ${parts.join(', ')}`
}

const EXCEPTION_LABEL: Record<string, string> = {
  duplicate_suspect: 'duplicate-suspect',
  overfill: 'overfill',
  late_or_unintended_execution: 'late-or-unintended',
  no_price_or_qty: 'no-price',
  product_unverified: 'product-unverified',
}

/** One line per execution exception: headline (as executed) and the alternative side by side. */
function ExceptionRow({ x }: { x: DataQualityException }) {
  return (
    <li className="opacity-80" data-testid={`dq-exception-${x.kind}-${x.session}`}>
      {EXCEPTION_LABEL[x.kind] ?? x.kind} {x.session} {x.symbol}: headline ({x.headline}){' '}
      {x.pnl_headline == null ? 'n/a' : rupees(x.pnl_headline)}, alternative{' '}
      {x.pnl_alternative == null ? 'n/a' : rupees(x.pnl_alternative)} - {x.detail} (orders{' '}
      {x.order_ids.join(', ')})
    </li>
  )
}

function SessionRow({ row }: { row: DataQualitySession }) {
  const cat = CATEGORY[row.reliability]
  return (
    <li className="flex flex-wrap items-center gap-1" data-testid={`dq-session-${row.session}`}>
      <span className="tabular-nums">{row.session}</span>
      <Badge variant={cat.variant}>{cat.label}</Badge>
      {row.reasons.map((r) => (
        <Badge key={r} variant="destructive">
          {r}
        </Badge>
      ))}
      {!row.in_default_window && <Badge variant="outline">outside default evaluation window</Badge>}
      <span className="tabular-nums">gross {rupees(row.gross)}</span>
      {row.pnl_policy_allocated !== 0 && (
        <span className="opacity-80">(policy {rupees(row.pnl_policy_allocated)})</span>
      )}
      <span className="opacity-80">
        {row.net === null
          ? (row.charges_note ?? 'net n/a')
          : `net ${rupees(row.net)}${(row.estimated_charge_fills ?? 0) > 0 ? ' est.' : ''}`}
      </span>
    </li>
  )
}

interface DataQualityBannerProps {
  quality?: DataQuality
}

/**
 * Shown only when the server's fill-derived paper source is on (STRATEGY_PNL_FILL_ACCOUNTING).
 * Reliability is per strategy-session: tag-verified, single-holder rule, policy-allocated, or
 * incomplete / integrity with reason chips. Unknown charges are a neutral note, not a failure.
 * Renders nothing when the block is absent (flag off, live mode).
 */
export function DataQualityBanner({ quality }: DataQualityBannerProps) {
  if (!quality) return null
  return (
    <Alert variant={quality.error ? 'warning' : 'default'} data-testid="data-quality">
      <Info className="h-4 w-4" />
      <div className="space-y-2 text-sm">
        <p className="font-medium">
          Source: Sandbox fills ({quality.start} to {quality.end}); default evaluation window from{' '}
          {quality.default_evaluation_start}
        </p>
        {quality.error && <p>Fill-derived data unavailable: {quality.error}</p>}
        {quality.strategies.some((s) => (s.charges.estimated_fills ?? 0) > 0) && (
          <p data-testid="dq-estimate-note">
            est. marks net figures that include fills with no recorded charge, priced at typical
            Sandbox charge rates; actual may differ.
          </p>
        )}
        {quality.strategies.map((s) => (
          <details key={s.strategy} data-testid={`data-quality-${s.strategy}`}>
            <summary className="cursor-pointer">
              <span className="font-medium">{s.strategy}</span> {sessionSummary(s)}
              {' - '}tag-verified {rupees(s.pnl_tag_verified)}, single-holder{' '}
              {rupees(s.pnl_single_holder)}, policy {rupees(s.pnl_policy_allocated)}
              {s.charges.net === null ? ` - ${s.charges.net_note ?? 'net n/a'}` : ''}
              {s.charges.net !== null && (s.charges.estimated_fills ?? 0) > 0
                ? ` - net ${rupees(s.charges.net)} est.`
                : ''}
            </summary>
            <ul className="ml-4 mt-1 space-y-1">
              {s.sessions.map((row) => (
                <SessionRow key={row.session} row={row} />
              ))}
            </ul>
            {s.integrity_exceptions.length > 0 && (
              <ul className="ml-4 mt-1 space-y-1">
                {s.integrity_exceptions.map((x) => (
                  <ExceptionRow key={`${x.kind}-${x.session}-${x.order_ids.join('-')}`} x={x} />
                ))}
              </ul>
            )}
          </details>
        ))}
      </div>
    </Alert>
  )
}
