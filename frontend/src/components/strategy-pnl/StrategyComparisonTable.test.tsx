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
