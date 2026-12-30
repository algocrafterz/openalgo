import type { ChargeBasesFields, ChargesEstimateNote, VerdictExclusions } from '@/api/strategyPnl'

/** Today in IST as YYYY-MM-DD - the platform trades Indian markets only. */
export function todayIst(): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(new Date())
}

export interface ChargeBasisRow {
  key: 'flattrade' | 'strict'
  label: string
  hint: string
  charges: number | null
  net: number | null
  winRate: number | null
}

export const FLATTRADE_LABEL = 'Flattrade (zero brokerage)'
export const STRICT_LABEL = 'Sandbox rate card (strict)'

/**
 * The two charge-basis rows of one scope, from the same fills; null when the scope has no
 * fill-derived leg (no second basis exists, so none is shown).
 */
export function chargeBasisRows(f: ChargeBasesFields | null | undefined): ChargeBasisRow[] | null {
  if (!f || !f.bases_legs) return null
  return [
    {
      key: 'flattrade',
      label: FLATTRADE_LABEL,
      hint: 'Flattrade schedule estimate, unconfirmed',
      charges: f.charges_flattrade_estimate ?? null,
      net: f.net_flattrade_estimate ?? null,
      winRate: f.net_win_rate_flattrade_estimate ?? null,
    },
    {
      key: 'strict',
      label: STRICT_LABEL,
      hint: '0.1% brokerage per order, capped at Rs 20',
      charges: f.charges_sandbox_strict ?? null,
      net: f.net_sandbox_strict ?? null,
      winRate: f.net_win_rate_sandbox_strict ?? null,
    },
  ]
}

/** "09:00-10:00" for an exit-hour bucket. */
export function hourLabel(hour: number): string {
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(hour)}:00-${pad((hour + 1) % 24)}:00`
}

/** "42m", "2h 05m" or "1d 3h" for a holding time in minutes; an em dash when unknown. */
export function fmtDuration(min: number | null | undefined): string {
  if (min == null || Number.isNaN(min)) return '—'
  const total = Math.max(0, Math.round(min))
  if (total < 60) return `${total}m`
  if (total < 1440) {
    return `${Math.floor(total / 60)}h ${String(total % 60).padStart(2, '0')}m`
  }
  return `${Math.floor(total / 1440)}d ${Math.floor((total % 1440) / 60)}h`
}

/** "30 Oct 2026" from YYYY-MM-DD; the input when it does not parse. */
export function fmtDate(iso: string | undefined): string {
  if (!iso) return ''
  const d = new Date(`${iso}T00:00:00`)
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' })
}

export function fmtR(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}R`
}

export function pnlClass(value: number): string {
  return value > 0 ? 'text-green-600' : value < 0 ? 'text-red-600' : ''
}

/** Plain-words reasons a trade has no R multiple, with counts. */
const R_REASON_TEXT: Record<string, string> = {
  no_signal_data: 'no signal records found',
  no_unique_signal_match: 'no single matching signal stop',
  zero_stop_distance: 'stop equal to entry',
}

export function rExcludedText(excluded: Record<string, number> | undefined): string | undefined {
  const parts = Object.entries(excluded ?? {})
    .filter(([, n]) => n > 0)
    .map(([reason, n]) => `${n} ${R_REASON_TEXT[reason] ?? reason}`)
  return parts.length ? `No R: ${parts.join(', ')}` : undefined
}

/** "N trades" or "M of N trades" for the R-multiple coverage. */
export function rCoverage(d: { r_covered?: number; r_total?: number }): string | undefined {
  if (!d.r_total) return undefined
  return d.r_covered === d.r_total ? `${d.r_total} trades` : `${d.r_covered} of ${d.r_total} trades`
}

/**
 * "charges Rs X = Y% of gross P&L" - how much of the gross P&L (winners less losers, before
 * charges) the charges take. Not gross profit: losers are netted in the denominator.
 */
export function chargesHint(
  d: {
    est_costs?: number | null
    charges_pct_of_gross?: number | null
    fee_basis_assumed?: boolean
  },
  format: (value: number) => string
): string | undefined {
  if (d.est_costs == null) return undefined
  const amount = format(d.est_costs)
  const note = d.fee_basis_assumed ? ' [assumed broker rates]' : ''
  if (d.charges_pct_of_gross == null) return `charges ${amount} (no positive gross P&L)${note}`
  return `charges ${amount} = ${d.charges_pct_of_gross.toFixed(1)}% of gross P&L${note}`
}

/** "measured from N of M trades" - slippage is already in the P&L, so it is information only. */
export function slippageHint(d: {
  slippage_covered?: number
  slippage_total?: number
}): string | undefined {
  if (!d.slippage_total) return undefined
  return `already in P&L, measured on ${d.slippage_covered ?? 0} of ${d.slippage_total} trades`
}

/** Display word for a benchmark grade. */
export function gradeLabel(grade: string | null | undefined): string {
  switch (grade) {
    case 'poor':
      return 'Poor'
    case 'acceptable':
      return 'Acceptable'
    case 'good':
      return 'Good'
    case 'excellent':
      return 'Excellent'
    default:
      return 'Not graded'
  }
}

/** Short table label for an edge verdict. */
export function edgeShortLabel(verdict: string | undefined): string {
  switch (verdict) {
    case 'positive_supported':
      return 'Supported'
    case 'positive_inconclusive':
      return 'Positive, unproven'
    case 'negative':
      return 'Negative'
    case 'inconclusive':
      return 'Unclear'
    default:
      return 'Too few trades'
  }
}

/** Plain-words verdict sentence for the Edge check card. */
export function edgeVerdictText(verdict: string | undefined): string {
  switch (verdict) {
    case 'positive_supported':
      return 'Positive and statistically supported'
    case 'positive_inconclusive':
      return 'Positive but statistically inconclusive'
    case 'negative':
      return 'Negative expectancy'
    case 'inconclusive':
      return 'Inconclusive, not shown to be positive'
    default:
      return 'Insufficient sample'
  }
}

/** Where the charges behind a figure come from, with how many legs have each basis. */
export interface ChargesBasisFields {
  charges_basis?: 'recorded' | 'estimated' | 'estimated_typical' | 'mixed' | 'partial' | 'unknown'
  charges_recorded_legs?: number
  /** Legs priced at typical Sandbox rates because no charge was recorded (shown as est.). */
  charges_typical_estimate_legs?: number
  charges_include_estimate?: boolean
  charges_estimated_legs?: number
  charges_unknown_legs?: number
  charges_total_legs?: number
}

/** The basis of a set of legs from its counts, by the backend rule (charges_basis). */
export function basisFromCounts(
  recorded: number,
  estimated: number,
  unknown: number,
  typical = 0
): ChargesBasisFields {
  const total = recorded + estimated + unknown + typical
  const basis: ChargesBasisFields['charges_basis'] =
    total === 0 || estimated === total
      ? 'estimated'
      : recorded === total
        ? 'recorded'
        : unknown === total
          ? 'unknown'
          : unknown > 0
            ? 'partial'
            : typical === total
              ? 'estimated_typical'
              : 'mixed'
  return {
    charges_basis: basis,
    charges_typical_estimate_legs: typical,
    charges_include_estimate: typical > 0,
    charges_recorded_legs: recorded,
    charges_estimated_legs: estimated,
    charges_unknown_legs: unknown,
    charges_total_legs: total,
  }
}

function mixedCounts(d: ChargesBasisFields): string {
  return `${d.charges_recorded_legs ?? 0} of ${d.charges_total_legs ?? 0} recorded`
}

/** Label for the charges figure: recorded, estimated, not recorded, or a mix with the counts. */
export function chargesLabel(d: ChargesBasisFields): string {
  if (d.charges_basis === 'recorded') return 'Charges (recorded)'
  if (d.charges_basis === 'estimated_typical') return 'Charges (est., typical rates)'
  if (d.charges_basis === 'mixed' && hasTypicalEstimate(d))
    return `Charges (${mixedCounts(d)}, rest est.)`
  if (d.charges_basis === 'mixed' || d.charges_basis === 'partial')
    return `Charges (${mixedCounts(d)})`
  if (d.charges_basis === 'unknown') return 'Charges (not recorded)'
  return 'Est. charges'
}

/** Label for the P&L after charges, named for the kind of charges taken off. */
export function netLabel(d: ChargesBasisFields): string {
  if (d.charges_basis === 'recorded') return 'Net P&L (after recorded charges)'
  if (d.charges_basis === 'estimated_typical') return 'Net P&L (after est. charges)'
  if (d.charges_basis === 'mixed' && hasTypicalEstimate(d))
    return `Net P&L (after charges, est.: ${d.charges_typical_estimate_legs ?? 0} of ${d.charges_total_legs ?? 0} legs estimated)`
  if (d.charges_basis === 'mixed') return `Net P&L (after charges, ${mixedCounts(d)})`
  if (d.charges_basis === 'partial' || d.charges_basis === 'unknown')
    return `Net P&L (after recorded charges, ${mixedCounts(d)})`
  return 'Net P&L (after est. charges)'
}

/** "recorded" or "estimated": the kind of charge behind a "trades with ... charges" count. */
export function knownChargesWord(d: ChargesBasisFields): string {
  if (d.charges_basis === 'estimated' || d.charges_basis === 'estimated_typical') return 'estimated'
  if (d.charges_basis === 'mixed' && hasTypicalEstimate(d)) return 'recorded or estimated'
  if (d.charges_basis === undefined || d.charges_basis === 'mixed') return 'known'
  return 'recorded'
}

/** One sentence naming where the charges behind the figures come from, by their basis. */
export function chargesSourceSentence(d: ChargesBasisFields): string {
  if (d.charges_basis === 'estimated_typical')
    return `Charges are estimated from typical Sandbox charge rates for all ${d.charges_total_legs ?? 0} trade legs; actual may differ.`
  if (hasTypicalEstimate(d) && d.charges_basis === 'mixed')
    return `Charges are recorded for ${d.charges_recorded_legs ?? 0} of ${d.charges_total_legs ?? 0} trade legs and estimated from typical Sandbox charge rates for ${d.charges_typical_estimate_legs ?? 0}; actual may differ.`
  switch (d.charges_basis) {
    case 'recorded':
      return 'Charges are the amounts recorded for each trade.'
    case 'mixed':
      return `Charges are recorded for ${d.charges_recorded_legs ?? 0} of ${d.charges_total_legs ?? 0} trade legs and estimated for the rest.`
    case 'partial':
    case 'unknown':
      return `Charges are recorded for ${d.charges_recorded_legs ?? 0} of ${d.charges_total_legs ?? 0} trade legs; legs with an unknown charge are left out, never counted as zero.`
    default:
      return 'Charges are estimates from the broker schedule, not amounts your broker reported.'
  }
}

/** "after recorded charges, 288 of 2532 trades" style coverage for a net figure set. */
export function netCoverageText(
  d: ChargesBasisFields,
  coverage: { costed: number; total: number } | undefined
): string {
  const word = knownChargesWord(d)
  if (!coverage || coverage.costed >= coverage.total)
    return `All figures are after ${word} charges.`
  return `Computed on the ${coverage.costed} of ${coverage.total} trades with ${word} charges; the other trades have an unknown charge and no net result, so they are left out, never counted as zero.`
}

/** True when a figure rests on legs priced at typical Sandbox rates, so it carries est. */
export function hasTypicalEstimate(d: ChargesBasisFields | undefined): boolean {
  return !!d && (d.charges_include_estimate === true || (d.charges_typical_estimate_legs ?? 0) > 0)
}

/** Suffix shown next to every net or charge figure that includes estimated legs. */
export const EST_TAG = 'est.'

/** "est." when the figure includes estimated legs, else an empty string. */
export function estSuffix(d: ChargesBasisFields | undefined): string {
  return hasTypicalEstimate(d) ? ` ${EST_TAG}` : ''
}

/** The page-level note: estimated date range and the basis. */
export function estimateNoteText(note: ChargesEstimateNote | null | undefined): string {
  if (!note) return ''
  const range =
    note.first_date && note.last_date
      ? ` (${fmtDate(note.first_date)} to ${fmtDate(note.last_date)})`
      : ''
  return `${note.legs} of ${note.total_legs} trade legs${range} have no recorded charge and use typical Sandbox charge rates; actual may differ. Net figures that include them are marked ${EST_TAG}`
}

/** A preliminary value with its sample label, or the reason it is unavailable. */
export function preliminaryText(
  value: number | null | undefined,
  label: string | null | undefined,
  reason: string | null | undefined,
  digits = 2
): { value: string; hint: string | undefined } {
  if (value == null || !Number.isFinite(value))
    return { value: '—', hint: reason ? `Not available: ${reason}` : undefined }
  return { value: value.toFixed(digits), hint: label ?? 'Preliminary, not evidence of an edge' }
}

/** One line for a verdict's sample: "42 trades, 11 sessions", or "42 of 60 trades assessed". */
export function sampleText(v: { trades: number; trades_total: number; sessions: number }): string {
  const trades =
    v.trades === v.trades_total
      ? `${v.trades} ${v.trades === 1 ? 'trade' : 'trades'}`
      : `${v.trades} of ${v.trades_total} trades assessed`
  return `${trades}, ${v.sessions} ${v.sessions === 1 ? 'session' : 'sessions'}`
}

/** Why trades were left out of a verdict, in words; empty when none were. */
export function exclusionText(e: VerdictExclusions | null | undefined): string {
  if (!e) return ''
  const parts = [
    e.unknown_charge_trades ? `${e.unknown_charge_trades} with charges not recorded` : '',
    e.incomplete_session_trades
      ? `${e.incomplete_session_trades} in ${e.incomplete_sessions} incomplete sessions`
      : '',
    e.policy_allocated_session_trades
      ? `${e.policy_allocated_session_trades} in ${e.policy_allocated_sessions} policy-allocated sessions`
      : '',
  ].filter(Boolean)
  return parts.length ? `Left out: ${parts.join('; ')}.` : ''
}
