import { describe, expect, it } from 'vitest'
import type { NotTradedRow } from '@/api/notTraded'
import {
  ANY,
  categoriesOf,
  clockOf,
  filterByCategory,
  formatPrice,
  modeLabel,
  parseDay,
  STATUS_BADGE,
  timeSpan,
  todayIST,
  totalsLine,
  unavailableText,
} from './notTraded'

function row(over: Partial<NotTradedRow> = {}): NotTradedRow {
  return {
    strategy: 'BREAKINGTRADE',
    symbol: 'PAGEIND',
    direction: 'LONG',
    entry: 31650,
    sl: 30812.68,
    tp: 32025,
    status: 'DECLINED',
    category: 'Reward to risk too low',
    reason: 'Reward to risk too low (0.45, minimum 0.75)',
    detail: '[validator:IGNORED] R:R 0.45 below minimum 0.75',
    count: 1,
    first_at: '2026-12-01T11:01:19.427146',
    last_at: '2026-12-01T11:01:19.427146',
    ids: [5443],
    sig_ids: ['A'],
    ...over,
  }
}

describe('days', () => {
  it('takes today from the IST clock, not the browser zone', () => {
    // 2026-12-01 20:00 UTC is already 2 December in IST.
    expect(todayIST(new Date('2026-12-01T20:00:00Z'))).toBe('2026-12-02')
    expect(todayIST(new Date('2026-12-01T05:00:00Z'))).toBe('2026-12-01')
  })

  it('accepts only a real calendar day', () => {
    expect(parseDay('2026-12-01', 'x')).toBe('2026-12-01')
    for (const bad of [null, '', 'today', '2026-13-01', '2026-02-30', '2026-1-1']) {
      expect(parseDay(bad, 'fallback')).toBe('fallback')
    }
  })
})

describe('times and prices', () => {
  it('reads the stored IST clock as written', () => {
    expect(clockOf('2026-12-01T11:01:19.427146')).toBe('11:01:19')
    expect(clockOf(null)).toBe('not recorded')
    expect(clockOf('garbage')).toBe('not recorded')
  })

  it('shows a span only for a group that crosses seconds', () => {
    expect(timeSpan(row())).toBe('11:01:19')
    expect(timeSpan(row({ count: 2, last_at: '2026-12-01T11:01:19.9' }))).toBe('11:01:19')
    expect(timeSpan(row({ count: 2, last_at: '2026-12-01T11:01:25.1' }))).toBe(
      '11:01:19 to 11:01:25'
    )
  })

  it('formats a missing price as a dash, never zero', () => {
    expect(formatPrice(null)).toBe('-')
    expect(formatPrice(undefined)).toBe('-')
    expect(formatPrice(31650)).toBe('31,650')
    expect(formatPrice(0)).toBe('0')
  })
})

describe('categories', () => {
  const rows = [
    row({ count: 2 }),
    row({ category: 'Already holding', ids: [1] }),
    row({ category: 'Already holding', ids: [2] }),
    row({ category: 'Order not confirmed', status: 'TIMEOUT', ids: [3] }),
  ]

  it('counts rows per category, largest first, ties by name', () => {
    expect(categoriesOf(rows)).toEqual([
      { category: 'Already holding', rows: 2 },
      { category: 'Reward to risk too low', rows: 2 },
      { category: 'Order not confirmed', rows: 1 },
    ])
  })

  it('filters by category and keeps all for any', () => {
    expect(filterByCategory(rows, ANY)).toHaveLength(4)
    expect(filterByCategory(rows, 'Already holding')).toHaveLength(2)
    expect(filterByCategory(rows, 'Nothing')).toHaveLength(0)
  })
})

describe('totals line', () => {
  const totals = {
    not_traded_rows: 18,
    rows_shown: 18,
    groups: 12,
    by_status: {},
    success_rows: 70,
    signals_total: 88,
  }

  it('states both numbers and the day', () => {
    expect(totalsLine(totals, true, '2026-12-01', ANY)).toBe('18 not traded of 88 signals today')
    expect(totalsLine(totals, false, '2026-11-30', ANY)).toBe(
      '18 not traded of 88 signals on 2026-11-30'
    )
    expect(totalsLine(totals, true, '2026-12-01', 'ORB')).toBe(
      '18 not traded of 88 signals today for ORB'
    )
  })

  it('shows nothing when there is no total to compare with', () => {
    expect(totalsLine({ ...totals, signals_total: 0 }, true, '2026-12-01', ANY)).toBeNull()
  })
})

describe('wording', () => {
  it('tells a failed order apart from a decline', () => {
    expect(STATUS_BADGE.DECLINED.tone).toBe('idle')
    expect(STATUS_BADGE.TIMEOUT.tone).toBe('warn')
    expect(STATUS_BADGE.REJECTED.tone).toBe('bad')
    expect(STATUS_BADGE.ERROR.tone).toBe('bad')
  })

  it('labels the stored mode as Live or Sandbox, and never invents one', () => {
    expect(modeLabel('live')).toBe('Live')
    expect(modeLabel('LIVE')).toBe('Live')
    expect(modeLabel('analyze')).toBe('Sandbox')
    expect(modeLabel('unknown')).toBe('Mode not recorded')
    expect(modeLabel('')).toBe('Mode not recorded')
    expect(modeLabel(undefined)).toBe('Mode not recorded')
  })

  it('names what to check when the log cannot be read, with no codes', () => {
    for (const reason of ['missing_file', 'missing_table', 'unreadable', null] as const) {
      const text = unavailableText(reason)
      expect(text).toMatch(/could not be read/)
      expect(text).not.toMatch(/sqlite|500|exception|paper|arm/i)
    }
  })
})
