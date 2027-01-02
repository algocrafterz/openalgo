export const fmt = (v: number | null | undefined, d = 2) => (v == null ? '-' : v.toFixed(d))

export const money = (v: number | null | undefined) =>
  v == null
    ? '-'
    : `${v < 0 ? '-' : ''}Rs ${Math.abs(v).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`

export const signed = (v: number | null | undefined, d = 2) =>
  v == null ? '-' : `${v > 0 ? '+' : ''}${v.toFixed(d)}`

export const pnlClass = (v: number | null | undefined) =>
  v == null || v === 0 ? '' : v > 0 ? 'text-green-700 dark:text-green-400' : 'text-red-600'

export function newKey(): string {
  return crypto.randomUUID().replace(/-/g, '')
}

/** Shift a YYYY-MM-DD day by n calendar days, skipping Saturday and Sunday. */
export function shiftTradingDay(day: string, n: number): string {
  const d = new Date(`${day}T00:00:00Z`)
  const step = n < 0 ? -1 : 1
  let left = Math.abs(n)
  while (left > 0) {
    d.setUTCDate(d.getUTCDate() + step)
    const wd = d.getUTCDay()
    if (wd !== 0 && wd !== 6) left -= 1
  }
  return d.toISOString().slice(0, 10)
}
