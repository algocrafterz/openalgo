import type { NotTradedRow, NotTradedStatus, NotTradedTotals } from '@/api/notTraded'
import type { Tone } from '@/components/ops/StatusBadge'

export const ANY = 'all'

export const STATUS_ORDER: NotTradedStatus[] = ['DECLINED', 'TIMEOUT', 'REJECTED', 'ERROR']

/** Badge text and colour. Declined is a normal outcome (grey); failures stand out. */
export const STATUS_BADGE: Record<NotTradedStatus, { label: string; tone: Tone }> = {
  DECLINED: { label: 'Declined', tone: 'idle' },
  TIMEOUT: { label: 'Not confirmed', tone: 'warn' },
  REJECTED: { label: 'Rejected', tone: 'bad' },
  ERROR: { label: 'Order failed', tone: 'bad' },
}

const DAY = /^\d{4}-\d{2}-\d{2}$/

/** Today's date in IST as YYYY-MM-DD, whatever the browser's own time zone is. */
export function todayIST(now: Date = new Date()): string {
  return new Date(now.getTime() + 330 * 60_000).toISOString().slice(0, 10)
}

/** A real calendar day in YYYY-MM-DD form, or the fallback. */
export function parseDay(value: string | null, fallback: string): string {
  if (!value || !DAY.test(value)) return fallback
  const d = new Date(`${value}T00:00:00Z`)
  return Number.isNaN(d.getTime()) || d.toISOString().slice(0, 10) !== value ? fallback : value
}

/** The stored time is already IST; take its clock part as written (no zone conversion). */
export function clockOf(stored: string | null): string {
  if (!stored) return 'not recorded'
  const m = /T(\d{2}:\d{2}:\d{2})/.exec(stored)
  return m ? m[1] : 'not recorded'
}

/** "11:01:19", or "11:01:19 to 11:01:21" when a group spans two different seconds. */
export function timeSpan(row: Pick<NotTradedRow, 'first_at' | 'last_at' | 'count'>): string {
  const first = clockOf(row.first_at)
  const last = clockOf(row.last_at)
  return row.count > 1 && last !== first && last !== 'not recorded' ? `${first} to ${last}` : first
}

export function formatPrice(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '-'
  return value.toLocaleString('en-IN', { maximumFractionDigits: 2 })
}

/** Distinct categories of the rows, with how many rows each holds, largest first. */
export function categoriesOf(rows: NotTradedRow[]): { category: string; rows: number }[] {
  const counts = new Map<string, number>()
  for (const r of rows) counts.set(r.category, (counts.get(r.category) ?? 0) + r.count)
  return [...counts.entries()]
    .map(([category, n]) => ({ category, rows: n }))
    .sort((a, b) => b.rows - a.rows || a.category.localeCompare(b.category))
}

export function filterByCategory(rows: NotTradedRow[], category: string): NotTradedRow[] {
  return category === ANY ? rows : rows.filter((r) => r.category === category)
}

/**
 * "N not traded of M signals today". Both numbers come from the same table and day, as rows.
 * Null when the total is zero, so a quiet day shows no "0 of 0".
 */
export function totalsLine(
  totals: NotTradedTotals,
  isToday: boolean,
  day: string,
  strategy: string
): string | null {
  if (totals.signals_total <= 0) return null
  const when = isToday ? 'today' : `on ${day}`
  const who = strategy && strategy !== ANY ? ` for ${strategy}` : ''
  return `${totals.not_traded_rows} not traded of ${totals.signals_total} signals ${when}${who}`
}

/** What the totals line counts, shown as its tooltip. */
export const TOTALS_BASIS =
  'Counted in the signal log for this day: declined signals and failed orders (not traded) out of declined, failed and successful rows. Each row is one logged signal, so a duplicate counts once per row.'

/** Plain text for a signal log that could not be read. */
export function unavailableText(reason: string | null): string {
  if (reason === 'missing_file') {
    return 'The signal log could not be read: the file was not found. Check that the signal engine has run on this machine.'
  }
  if (reason === 'missing_table') {
    return 'The signal log could not be read: it has no signals table yet. Check that the signal engine has started at least once.'
  }
  return 'The signal log could not be read right now. Try Refresh in a moment. If it keeps failing, check the app log.'
}

/** Trader wording for the stored trade mode: Live or Sandbox, never "analyze" or "paper". */
export function modeLabel(mode: string | null | undefined): string {
  const m = (mode ?? '').trim().toLowerCase()
  if (m === 'live') return 'Live'
  if (m === 'analyze') return 'Sandbox'
  return 'Mode not recorded'
}
