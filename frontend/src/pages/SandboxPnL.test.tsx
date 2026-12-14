import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@/test/test-utils'
import SandboxPnL from './SandboxPnL'

// My P&L History. Charges have been recorded only since a recent day, while
// the realized P&L covers the whole history, so the page must not show a
// lifetime net figure and must say what the charges figure covers.

type Day = {
  date: string
  realized_pnl: number | null
  total_mtm: number | null
  charges: number | null
  net_mtm: number | null
}

function day(date: string, realized: number | null, charges: number | null): Day {
  return {
    date,
    realized_pnl: realized,
    total_mtm: realized,
    charges,
    net_mtm: realized == null || charges == null ? null : realized - charges,
  }
}

// Newest first, as /sandbox/mypnl/api/data sends them.
const HISTORY: Day[] = [
  day('2026-12-11', 1200, 300.5),
  day('2026-12-10', -800, 250.25),
  day('2026-12-09', 8705.64, 7117.68),
  day('2026-12-08', 400, 100),
  day('2026-12-07', 0, 0), // no trades: a genuine zero
  day('2026-11-25', null, null), // trades, charges not recorded
]

function payload(daily: Day[]) {
  return {
    status: 'success',
    data: {
      summary: {
        today_realized_pnl: 0,
        positions_unrealized_pnl: 0,
        holdings_unrealized_pnl: 0,
        today_total_mtm: 0,
        all_time_realized_pnl: -51936.28,
        today_charges: 0,
        total_charges: 19290.18,
        today_net_mtm: 0,
        all_time_net_realized_pnl: -71226.46,
      },
      daily_pnl: daily.map((d) => ({
        ...d,
        positions_unrealized: d.realized_pnl == null ? null : 0,
        holdings_unrealized: d.realized_pnl == null ? null : 0,
        total_unrealized: d.realized_pnl == null ? null : 0,
        portfolio_value: 10000000,
      })),
      positions: [],
      holdings: [],
      trades: [],
    },
  }
}

function open(daily: Day[]) {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve(payload(daily)) })
  )
  return render(<SandboxPnL />)
}

describe('SandboxPnL lifetime figures', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('shows no lifetime net of charges figure', async () => {
    open(HISTORY)
    expect(await screen.findByText('All-Time Gross Realized P&L')).toBeInTheDocument()
    expect(screen.queryByText('Realized Net of Charges')).not.toBeInTheDocument()
    expect(screen.queryByText(/71,226\.46/)).not.toBeInTheDocument()
  })

  it('keeps the lifetime gross realized P&L', async () => {
    open(HISTORY)
    expect(await screen.findByText(/51,936\.28/)).toBeInTheDocument()
  })

  it('labels the charges figure with the first day charges were recorded', async () => {
    open(HISTORY)
    const coverage = await screen.findByTestId('charges-coverage')
    expect(coverage).toHaveTextContent('Charges recorded since 2026-12-08')
    expect(screen.getByText(/19,290\.18/)).toBeInTheDocument()
  })

  it('says partial coverage when the history may start before the first recorded day', async () => {
    // The first recorded day is the oldest row the page has, so earlier
    // charges cannot be ruled out.
    open(HISTORY.slice(0, 4))
    const coverage = await screen.findByTestId('charges-coverage')
    expect(coverage).toHaveTextContent('Partial coverage, first recorded 2026-12-08')
  })

  it('says partial coverage when a later day with trades has no recorded charges', async () => {
    open([day('2026-12-12', 500, null), ...HISTORY])
    const coverage = await screen.findByTestId('charges-coverage')
    expect(coverage).toHaveTextContent('Partial coverage, first recorded 2026-12-08')
  })

  it('names no day when no history row has recorded charges', async () => {
    open([day('2026-12-07', 0, 0), day('2026-11-25', null, null)])
    const coverage = await screen.findByTestId('charges-coverage')
    expect(coverage).toHaveTextContent(/^Partial coverage$/)
  })

  it('keeps Not recorded and genuine zero history rows apart', async () => {
    open(HISTORY)
    const missing = await screen.findByText('2026-11-25')
    expect(missing.closest('tr')).toHaveTextContent(/Not recorded/)
    const zero = screen.getByText('2026-12-07')
    expect(zero.closest('tr')).not.toHaveTextContent(/Not recorded/)
  })
})
