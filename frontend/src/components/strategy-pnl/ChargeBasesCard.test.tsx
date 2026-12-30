import { render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { ChargeBasesFields } from '@/api/strategyPnl'
import { ChargeBasesCard, ChargeBasesTable } from '@/components/strategy-pnl/ChargeBasesCard'
import { chargeBasisRows } from '@/lib/strategyPnlView'

const money = (v: number) => `Rs ${v.toFixed(2)}`

const tail: ChargeBasesFields = {
  bases_legs: 25,
  bases_gross: 1250.2,
  charges_flattrade_estimate: 405.72,
  net_flattrade_estimate: 844.48,
  net_win_rate_flattrade_estimate: 56,
  charges_sandbox_strict: 1569.86,
  net_sandbox_strict: -319.66,
  net_win_rate_sandbox_strict: 56,
}

describe('chargeBasisRows', () => {
  it('returns both bases in a fixed order', () => {
    const rows = chargeBasisRows(tail)
    expect(rows?.map((r) => r.label)).toEqual([
      'Flattrade (zero brokerage)',
      'Sandbox rate card (strict)',
    ])
    expect(rows?.[0]).toMatchObject({ charges: 405.72, net: 844.48 })
    expect(rows?.[1]).toMatchObject({ charges: 1569.86, net: -319.66 })
  })

  it('returns null without a fill-derived leg', () => {
    expect(chargeBasisRows({ bases_legs: 0 })).toBeNull()
    expect(chargeBasisRows(null)).toBeNull()
    expect(chargeBasisRows(undefined)).toBeNull()
  })
})

describe('ChargeBasesTable', () => {
  it('shows both bases side by side', () => {
    render(<ChargeBasesCard bases={tail} formatCurrency={money} />)
    const flat = within(screen.getByTestId('charge-basis-flattrade'))
    expect(flat.getByText('Flattrade (zero brokerage)')).toBeTruthy()
    expect(flat.getByText('Rs 405.72')).toBeTruthy()
    expect(flat.getByText('Rs 844.48')).toBeTruthy()
    const strict = within(screen.getByTestId('charge-basis-strict'))
    expect(strict.getByText('Sandbox rate card (strict)')).toBeTruthy()
    expect(strict.getByText('Rs 1569.86')).toBeTruthy()
    expect(strict.getByText('Rs -319.66')).toBeTruthy()
  })

  it('shows a dash for a withheld basis and nothing without legs', () => {
    const { container, rerender } = render(
      <ChargeBasesTable
        bases={{ ...tail, charges_flattrade_estimate: null, net_flattrade_estimate: null }}
        formatCurrency={money}
      />
    )
    const flat = within(screen.getByTestId('charge-basis-flattrade'))
    expect(flat.getAllByText('—').length).toBe(2)
    rerender(<ChargeBasesTable bases={{ bases_legs: 0 }} formatCurrency={money} />)
    expect(container.innerHTML).toBe('')
  })
})
