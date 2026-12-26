import { render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { StrategyComparisonRow } from '@/api/strategyPnl'
import { StrategyComparisonTable } from './StrategyComparisonTable'

const money = (v: number) => `Rs ${v.toFixed(2)}`

const row = (strategy: string, max_drawdown: number | null) =>
  ({
    strategy,
    max_drawdown,
    net_after_costs: 100,
    trades_count: 3,
  }) as unknown as StrategyComparisonRow

describe('StrategyComparisonTable drawdown', () => {
  it('shows a positive rupee magnitude, red only for a real fall and neutral at zero', () => {
    render(
      <StrategyComparisonTable
        rows={[row('FALL', -320.5), row('FLAT', 0)]}
        selected={null}
        onSelect={() => {}}
        formatCurrency={money}
      />
    )
    expect(screen.getByText('Max drawdown (net, Rs, by day)')).toBeInTheDocument()
    const fall = within(screen.getByText('FALL').closest('tr') as HTMLElement).getByText(
      'Rs 320.50'
    )
    expect(fall).toHaveClass('text-red-600')
    const flat = within(screen.getByText('FLAT').closest('tr') as HTMLElement).getByText('Rs 0.00')
    expect(flat).not.toHaveClass('text-red-600')
  })
})

describe('StrategyComparisonTable net per trade', () => {
  it('is the net P&L over every trade, not the assessed-only edge mean, and a dash when withheld', () => {
    const orb = {
      strategy: 'ORB',
      net_after_costs: 301.75,
      net_per_trade: 37.72,
      net_expectancy: 95.01,
      trades_count: 8,
      charges_known: true,
    } as unknown as StrategyComparisonRow
    const partial = {
      strategy: 'OLD',
      net_after_costs: null,
      net_per_trade: null,
      net_expectancy: 12.5,
      trades_count: 257,
      charges_known: false,
    } as unknown as StrategyComparisonRow
    render(
      <StrategyComparisonTable
        rows={[orb, partial]}
        selected={null}
        onSelect={() => {}}
        formatCurrency={money}
      />
    )
    const orbRow = within(screen.getByText('ORB').closest('tr') as HTMLElement)
    expect(orbRow.getByText('Rs 37.72')).toBeInTheDocument()
    expect(orbRow.queryByText('Rs 95.01')).not.toBeInTheDocument()
    const oldRow = within(screen.getByText('OLD').closest('tr') as HTMLElement)
    expect(oldRow.queryByText('Rs 12.50')).not.toBeInTheDocument()
    expect(oldRow.queryByText('Rs 0.00')).not.toBeInTheDocument()
    expect(screen.getByText(/net figures are withheld \(1 of 2 strategies\)/)).toBeInTheDocument()
  })
})

describe('StrategyComparisonTable estimated charges and preliminary ratios', () => {
  const est = {
    strategy: 'EST',
    net_after_costs: 250,
    net_per_trade: 25,
    charges_per_trade: 30,
    gross_per_trade: 55,
    trades_count: 10,
    charges_known: true,
    charges_include_estimate: true,
    charges_basis: 'mixed',
    charges_recorded_legs: 4,
    charges_typical_estimate_legs: 6,
    charges_unknown_legs: 0,
    charges_total_legs: 10,
    sharpe_ratio: null,
    sharpe_preliminary: 1.5,
    sortino_ratio: null,
    sortino_preliminary: null,
    sortino_preliminary_reason:
      'no session fell below the target, so there is no downside to measure',
    preliminary_label: 'Preliminary, 8 sessions, not evidence of an edge',
    calmar_ratio: null,
    t_stat: null,
    t_stat_preliminary: 2.1,
    edge_preliminary_label: 'Preliminary, 10 trades, not evidence of an edge',
  } as unknown as StrategyComparisonRow
  const exact = {
    strategy: 'EXACT',
    net_after_costs: 90,
    net_per_trade: 9,
    trades_count: 10,
    charges_known: true,
    charges_include_estimate: false,
    sharpe_ratio: 0.7,
  } as unknown as StrategyComparisonRow

  it('marks est. only on rows that include estimated legs, and notes the basis', () => {
    render(
      <StrategyComparisonTable
        rows={[est, exact]}
        selected={null}
        onSelect={() => {}}
        formatCurrency={money}
      />
    )
    const estRow = within(screen.getByText('EST').closest('tr') as HTMLElement)
    expect(estRow.getByText('Rs 250.00 est.')).toBeInTheDocument()
    const exactRow = within(screen.getByText('EXACT').closest('tr') as HTMLElement)
    expect(exactRow.getByText('Rs 90.00')).toBeInTheDocument()
    expect(
      screen.getByText(/typical\s+Sandbox charge rates; actual may differ/)
    ).toBeInTheDocument()
  })

  it('shows preliminary ratios marked * with the sample label on hover, validated ones plain', () => {
    render(
      <StrategyComparisonTable
        rows={[est, exact]}
        selected={null}
        onSelect={() => {}}
        formatCurrency={money}
      />
    )
    const estRow = within(screen.getByText('EST').closest('tr') as HTMLElement)
    const sharpe = estRow.getByText('1.50*')
    expect(sharpe).toHaveAttribute('title', 'Preliminary, 8 sessions, not evidence of an edge')
    expect(estRow.getByText('2.10*')).toHaveAttribute(
      'title',
      'Preliminary, 10 trades, not evidence of an edge'
    )
    // not computable: a dash with the reason, never inf or NaN
    const dashes = estRow.getAllByText('—')
    expect(dashes.some((d) => /no downside to measure/.test(d.getAttribute('title') ?? ''))).toBe(
      true
    )
    expect(
      within(screen.getByText('EXACT').closest('tr') as HTMLElement).getByText('0.70')
    ).toBeInTheDocument()
  })
})
