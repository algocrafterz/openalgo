/**
 * The Performance page after the cleanup: labels follow the charges basis, nothing is shown
 * against an assumed capital, one verdict per strategy, a nine-column comparison, a Detail
 * section, and a Sandbox versus Live block with trader-readable empty states.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, within } from '@/test/test-utils'

const status = vi.fn()
const compare = vi.fn()
const daily = vi.fn()

vi.mock('@/api/discretionaryPnl', () => ({
  discretionaryPnlApi: { status: () => status() },
}))
vi.mock('@/api/strategyPnl', () => ({
  strategyPnlApi: {
    compare: (...a: unknown[]) => compare(...a),
    daily: (...a: unknown[]) => daily(...a),
    exportTrades: vi.fn(),
    excursions: vi.fn().mockResolvedValue({ status: 'success' }),
    listReports: vi.fn().mockResolvedValue([]),
  },
  strategyReportUrl: (f: string) => f,
}))
vi.mock('@/hooks/useOrderEventRefresh', () => ({ useOrderEventRefresh: vi.fn() }))
vi.mock('@/components/discretionary-pnl/DiscretionaryPerformance', () => ({
  DiscretionaryPerformance: () => null,
}))
vi.mock('@/components/strategy-pnl/EquityDrawdownChart', () => ({
  EquityDrawdownChart: () => null,
  GROSS_LINE_COLOR: '#2563eb',
}))
vi.mock('@/components/strategy-pnl/StrategyReports', () => ({ StrategyReports: () => null }))
vi.mock('@/components/strategy-pnl/MarketStateCard', () => ({ MarketStateCard: () => null }))
vi.mock('@/components/DataHealthBanner', () => ({ DataHealthBanner: () => null }))
vi.mock('@/components/socket/SocketProvider', () => ({
  useSocketContext: () => ({ socket: { on: () => {}, off: () => {} }, playAlertSound: () => {} }),
}))

const { default: StrategyDailyPerformance } = await import('./StrategyDailyPerformance')

function renderPage() {
  window.history.pushState({}, '', '/strategy-pnl/daily?period=30d')
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <StrategyDailyPerformance />
    </QueryClientProvider>
  )
}

const verdict = {
  state: 'preliminary',
  label: 'Preliminary',
  trades: 12,
  trades_total: 12,
  sessions: 4,
  min_trades: 30,
  min_sessions: 10,
}

function dailyBody(extra: Record<string, unknown> = {}) {
  return {
    status: 'success',
    mode: 'analyze',
    start_date: '2026-11-01',
    end_date: '2026-11-20',
    trades_count: 12,
    net_profit: 500,
    net_after_costs: 380,
    est_costs: 120,
    avg_charge_per_trade: 10,
    gross_per_trade: 41.67,
    net_win_rate: 58.3,
    net_trades: 12,
    expectancy: 31.67,
    expectancy_trades: 12,
    expectancy_trades_total: 12,
    max_drawdown: -210,
    max_drawdown_trades: 12,
    max_drawdown_trades_total: 12,
    calmar_ratio: null,
    calmar_sessions: 4,
    calmar_sessions_required: 60,
    sharpe_ratio: null,
    sortino_ratio: null,
    charges_basis: 'recorded',
    charges_recorded_legs: 12,
    charges_total_legs: 12,
    verdict,
    // A leftover capital view from an older server must not render.
    capital_view: { capital: 1000000, strategies: 1, return_pct: 12.5 },
    ...extra,
  }
}

const row = {
  strategy: 'ORB',
  trades_count: 12,
  win_rate: 60,
  profit_factor: 1.4,
  net_profit: 500,
  expectancy: 31.67,
  sharpe_ratio: null,
  max_drawdown: -210,
  best_win_streak: 3,
  best_loss_streak: 2,
  est_costs: 120,
  net_after_costs: 380,
  net_expectancy: 31.67,
  net_win_rate: 58.3,
  net_profit_factor: 1.3,
  gross_per_trade: 41.67,
  charges_per_trade: 10,
  charges_basis: 'recorded',
  charges_recorded_legs: 12,
  charges_total_legs: 12,
  verdict,
  // Fields an older server still sends: no longer a column.
  overall_grade: 'good',
  validation_label: 'Validated',
  return_on_capital_pct: 12.5,
  max_drawdown_pct: -4.2,
}

const side = {
  trades: 12,
  net_trades: 12,
  net_pnl: 380,
  net_per_trade: 31.67,
  gross_per_trade: 41.67,
  charges_per_trade: 10,
  charges_basis: 'recorded',
  slippage_per_trade: null,
  slippage_covered: 0,
  slippage_total: 0,
}

function compareBody(modeComparison: unknown) {
  return {
    status: 'success',
    mode: 'analyze',
    strategies: [row],
    all_strategies: ['ORB'],
    mode_comparison: modeComparison,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  status.mockResolvedValue(false)
  daily.mockResolvedValue(dailyBody())
  compare.mockResolvedValue(
    compareBody({
      rows: [{ strategy: 'ORB', sandbox: side, live: null }],
      sandbox_trades: 12,
      live_trades: 0,
    })
  )
})

describe('charges labels follow the charges basis', () => {
  it('says recorded when every leg is recorded', async () => {
    renderPage()
    expect(await screen.findByText('Net P&L (after recorded charges)')).toBeInTheDocument()
    expect(screen.getByText('Charges (recorded) per trade')).toBeInTheDocument()
    expect(screen.queryByText(/Est\. charges/)).not.toBeInTheDocument()
  })

  it('says estimated when none is recorded', async () => {
    daily.mockResolvedValue(
      dailyBody({ charges_basis: 'estimated', charges_recorded_legs: 0, charges_total_legs: 12 })
    )
    renderPage()
    expect(await screen.findByText('Net P&L (after est. charges)')).toBeInTheDocument()
    expect(screen.getByText('Est. charges per trade')).toBeInTheDocument()
  })

  it('states the counts when the basis is mixed', async () => {
    daily.mockResolvedValue(
      dailyBody({ charges_basis: 'mixed', charges_recorded_legs: 3, charges_total_legs: 12 })
    )
    renderPage()
    expect(await screen.findByText('Net P&L (after charges, 3 of 12 recorded)')).toBeInTheDocument()
    expect(screen.getByText('Charges (3 of 12 recorded) per trade')).toBeInTheDocument()
  })
})

describe('nothing is shown against an assumed capital', () => {
  it('has no capital box, no what-if, no return on capital and no percent drawdown', async () => {
    const { container } = renderPage()
    await screen.findByText('Net P&L (after recorded charges)')
    expect(screen.queryByLabelText('Capital per strategy (Rs)')).not.toBeInTheDocument()
    const text = container.textContent ?? ''
    expect(text).not.toMatch(/Return on capital|allocated Rs|% of capital|Drawdown % \(net\)/)
    expect(text).not.toMatch(/\(scaled\)/)
    expect(daily.mock.calls[0]).toHaveLength(3)
  })
})

describe('one verdict per strategy', () => {
  it('shows Preliminary with trades and sessions, and no Grade, Validation or Evaluation', async () => {
    const { container } = renderPage()
    await screen.findByText('Net P&L (after recorded charges)')
    expect(screen.getAllByText('Preliminary').length).toBeGreaterThan(0)
    expect(screen.getAllByText('12 trades, 4 sessions').length).toBeGreaterThan(0)
    const text = container.textContent ?? ''
    expect(text).not.toMatch(/Strategy Evaluation|Validation|Grading|Validated/)
    expect(screen.queryByRole('columnheader', { name: 'Grade' })).not.toBeInTheDocument()
    expect(screen.queryByText('Edge check')).not.toBeInTheDocument()
  })

  it('does not call a small sample positive even when it is profitable', async () => {
    renderPage()
    await screen.findByText('Net P&L (after recorded charges)')
    expect(screen.queryByText('Positive after charges')).not.toBeInTheDocument()
  })
})

describe('strategy comparison table', () => {
  it('has exactly the fifteen columns (two charge-basis net columns added)', async () => {
    renderPage()
    const table = await screen.findByTestId('comparison-table')
    const headers = within(table)
      .getAllByRole('columnheader')
      .map((h) => h.textContent)
    expect(headers).toEqual([
      'Strategy',
      'Verdict',
      'Net P&L',
      'Net per trade',
      'Net, Flattrade (zero brokerage)',
      'Net, Sandbox rate card (strict)',
      'Win rate (net)',
      'Profit factor (net)',
      'Max drawdown (net, Rs, by day)',
      'Gross vs charges per trade',
      'Sharpe (net)',
      'Sortino (net)',
      'Calmar (net)',
      't-stat (net)',
      'Trades',
    ])
    expect(within(table).getByText('ORB')).toBeInTheDocument()
  })
})

describe('Detail section and Calmar', () => {
  it('keeps Sharpe and Sortino in a collapsed Detail section', async () => {
    renderPage()
    const detail = await screen.findByTestId('performance-detail')
    expect(detail).not.toHaveAttribute('open')
    expect(within(detail).getByText('Sharpe (net)')).toBeInTheDocument()
    expect(within(detail).getByText('Sortino (net)')).toBeInTheDocument()
  })

  it('shows one Calmar, withheld with its reason and session count', async () => {
    renderPage()
    await screen.findByText('Net P&L (after recorded charges)')
    // one card; the comparison table header carries the same name since the metric columns were added
    expect(screen.getAllByText('Calmar (net)').filter((el) => el.tagName !== 'TH')).toHaveLength(1)
    expect(screen.getByText('Calmar withheld: 4 of 60 sessions')).toBeInTheDocument()
    expect(screen.getAllByText(/Max drawdown \(net, Rs\)/)).toHaveLength(1)
  })
})

describe('Sandbox versus Live', () => {
  it('says there are no Live trades yet when the Live side is empty', async () => {
    renderPage()
    expect(await screen.findByText('Sandbox versus Live')).toBeInTheDocument()
    expect(screen.getAllByText(/No Live trades yet/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/Live entry slippage against the alert:/)).not.toBeInTheDocument()
  })

  it('shows both sides with sample counts and Live slippage with its coverage', async () => {
    compare.mockResolvedValue(
      compareBody({
        rows: [
          {
            strategy: 'ORB',
            sandbox: side,
            live: {
              ...side,
              trades: 5,
              net_trades: 5,
              net_pnl: -40,
              net_per_trade: -8,
              charges_basis: 'estimated',
              slippage_per_trade: 1.5,
              slippage_covered: 4,
              slippage_total: 5,
            },
          },
        ],
        sandbox_trades: 12,
        live_trades: 5,
      })
    )
    renderPage()
    expect(await screen.findByText('Live (5 trades)')).toBeInTheDocument()
    expect(screen.getByText('Sandbox (12 trades)')).toBeInTheDocument()
    expect(screen.getByText(/measured on 4 of 5 Live trades/)).toBeInTheDocument()
    expect(screen.queryByText(/No Live trades yet/)).not.toBeInTheDocument()
  })

  it('shows no slippage figure when no Live trade could be matched to an alert', async () => {
    compare.mockResolvedValue(
      compareBody({
        rows: [
          {
            strategy: 'ORB',
            sandbox: side,
            live: { ...side, trades: 3, net_trades: 3, slippage_covered: 0, slippage_total: 3 },
          },
        ],
        sandbox_trades: 12,
        live_trades: 3,
      })
    )
    renderPage()
    expect(await screen.findByText(/Live entry slippage is not available/)).toBeInTheDocument()
    expect(screen.queryByText(/per trade on average/)).not.toBeInTheDocument()
  })
})

describe('empty states', () => {
  it('says No Live trades yet in Live mode with no closed trades', async () => {
    daily.mockResolvedValue({ status: 'success', mode: 'live', trades_count: 0 })
    renderPage()
    // Once as the page empty state, once in the Sandbox versus Live block.
    expect((await screen.findAllByText('No Live trades yet')).length).toBeGreaterThan(0)
    expect(screen.queryByText('Net P&L (after recorded charges)')).not.toBeInTheDocument()
  })
})
