import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { StrategyDailyPerformance } from '@/api/strategyPnl'
import { EdgeCheckCard } from './EdgeCheckCard'

const money = (v: number) => `Rs ${v.toFixed(2)}`

describe('EdgeCheckCard preliminary block', () => {
  it('shows labelled preliminary statistics when the validated check lacks a sample', () => {
    const daily = {
      status: 'success',
      edge_verdict: 'insufficient_sample',
      edge_trades: 6,
      edge_trades_total: 6,
      edge_days: 4,
      net_expectancy: 22.5,
      t_stat: 0.9,
      expectancy_preliminary: 22.5,
      t_stat_preliminary: 0.9,
      day_t_stat_preliminary: 1.1,
      expectancy_ci90_preliminary: [-30, 75],
      expectancy_ci95_preliminary: [-45, 90],
      edge_preliminary_days: 4,
      edge_preliminary_label: 'Preliminary, 6 trades, not evidence of an edge',
    } as unknown as StrategyDailyPerformance
    render(<EdgeCheckCard daily={daily} formatCurrency={money} />)
    const block = screen.getByTestId('edge-preliminary')
    expect(block).toHaveTextContent('Preliminary, 6 trades, not evidence of an edge')
    expect(block).toHaveTextContent('Rs -45.00 to Rs 90.00')
    expect(block).toHaveTextContent('1.10')
  })

  it('states the reason and shows a dash when the sample cannot support a statistic', () => {
    const daily = {
      status: 'success',
      edge_verdict: 'insufficient_sample',
      edge_trades: 3,
      expectancy_preliminary: 5,
      t_stat_preliminary: null,
      edge_preliminary_reason: 'every trade has the same result, so the spread is zero',
      edge_preliminary_label: 'Preliminary, 3 trades, not evidence of an edge',
    } as unknown as StrategyDailyPerformance
    render(<EdgeCheckCard daily={daily} formatCurrency={money} />)
    expect(screen.getByTestId('edge-preliminary')).toHaveTextContent('spread is zero')
    expect(screen.getByTestId('edge-preliminary')).not.toHaveTextContent(/Infinity|NaN/)
  })

  it('shows no preliminary block once the validated check has its sample', () => {
    const daily = {
      status: 'success',
      edge_verdict: 'positive_supported',
      edge_trades: 40,
    } as unknown as StrategyDailyPerformance
    render(<EdgeCheckCard daily={daily} formatCurrency={money} />)
    expect(screen.queryByTestId('edge-preliminary')).not.toBeInTheDocument()
  })
})
