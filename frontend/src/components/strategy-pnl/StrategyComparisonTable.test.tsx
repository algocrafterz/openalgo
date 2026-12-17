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
