/** Short exit-reason label for a closed trade, with the full detail for a tooltip.
 *  Display only: the values come from the signal engine's recorded EXIT rows. */

export interface ExitReasonFields {
  exit_types?: string[] | null
  exit_class?: string | null
  exit_cause?: string | null
  exit_detail?: string | null
  signal_price?: number | null
  slippage_r?: number | null
}

export interface ExitReasonView {
  label: string
  title: string
  known: boolean
}

const LABELS: Record<string, string> = {
  SL: 'SL',
  TRAILING_STOP: 'Trailing stop',
  TP1: 'TP1',
  'TP1.5': 'TP1.5',
  TP2: 'TP2',
  TP3: 'TP3',
  TP: 'TP',
  'NO-PROGRESS': 'No progress',
  TIME: 'Time exit',
  SQUAREOFF: 'EOD',
  EOD: 'EOD',
  RECONCILED: 'Reconciled',
  INITIAL_STOP_SAFETY: 'Safety stop',
  MANUAL: 'Manual',
  EXIT: 'Exit',
}

const CAUSE_LABELS: Record<string, string> = {
  ENTRY_REJECTED_SLIPPAGE: 'slipped',
  ENTRY_REJECTED_TP_OVERSHOT: 'TP overshot',
}

const CLASS_TEXT: Record<string, string> = {
  BAD_FILL_CLOSE: 'Closed by the bad-fill guard',
  TIME_EXIT: 'Closed by the clock',
  RECONCILED: 'Closed by a restart reconcile',
  STRATEGY_EXIT: 'Strategy exit',
}

function badFillLabel(t: ExitReasonFields): string {
  const cause = t.exit_cause ?? ''
  if (cause === 'ENTRY_REJECTED_SLIPPAGE' && t.slippage_r != null) {
    return `Bad fill (slipped ${t.slippage_r.toFixed(2)}R)`
  }
  const short = CAUSE_LABELS[cause]
  return short ? `Bad fill (${short})` : 'Bad fill'
}

export function exitReason(t: ExitReasonFields): ExitReasonView {
  const types = (t.exit_types ?? []).filter((x) => typeof x === 'string' && x.trim() !== '')
  const isBadFill = t.exit_class === 'BAD_FILL_CLOSE' || types.includes('BAD_FILL_CLOSE')
  if (types.length === 0 && !isBadFill) {
    return { label: '\u2014', title: 'Exit reason not recorded', known: false }
  }
  const raw = types.join(' + ')
  const parts: string[] = []
  let known = true
  let label: string
  if (isBadFill) {
    label = badFillLabel(t)
  } else {
    label = types
      .map((x) => {
        const mapped = LABELS[x.toUpperCase()]
        if (!mapped) known = false
        return mapped ?? x
      })
      .join(' + ')
  }
  if (raw) parts.push(`Exit type: ${raw}`)
  if (t.exit_class) parts.push(`Class: ${CLASS_TEXT[t.exit_class] ?? t.exit_class}`)
  if (t.exit_cause) parts.push(`Cause: ${t.exit_cause}`)
  if (t.signal_price != null) parts.push(`Signal price: ${t.signal_price.toFixed(2)}`)
  if (t.exit_detail) parts.push(t.exit_detail)
  return { label, title: parts.join('\n'), known }
}
