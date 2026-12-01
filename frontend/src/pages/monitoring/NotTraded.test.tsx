import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@/test/test-utils'

const http = vi.hoisted(() => ({ get: vi.fn() }))

vi.mock('@/api/client', () => ({
  webClient: { get: http.get, post: vi.fn(), delete: vi.fn() },
  apiClient: { post: vi.fn(), get: vi.fn() },
  authClient: { post: vi.fn() },
  fetchCSRFToken: vi.fn(),
  default: { post: vi.fn(), get: vi.fn() },
}))

import NotTraded from './NotTraded'

function group(over: Record<string, unknown> = {}) {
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
    count: 2,
    first_at: '2026-11-30T11:01:19.433669',
    last_at: '2026-11-30T11:01:19.448059',
    ids: [5443, 5444],
    sig_ids: ['BTO290', 'BTO3e8'],
    ...over,
  }
}

function day(over: Record<string, unknown> = {}) {
  return {
    day: '2026-11-30',
    available: true,
    unavailable_reason: null,
    rows: [
      group(),
      group({
        strategy: 'EVWAP-EARLY-PY',
        symbol: 'CHOLAFIN',
        status: 'TIMEOUT',
        category: 'Order not confirmed',
        reason: 'Order was not confirmed. Check the orderbook before sending it again',
        detail: 'Request timed out',
        count: 1,
        ids: [5402],
        sig_ids: [],
      }),
    ],
    strategies: ['BREAKINGTRADE', 'EVWAP-EARLY-PY'],
    truncated: false,
    row_limit: 500,
    totals: {
      not_traded_rows: 3,
      rows_shown: 3,
      groups: 2,
      by_status: { DECLINED: 2, TIMEOUT: 1 },
      success_rows: 70,
      signals_total: 73,
    },
    ...over,
  }
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <NotTraded />
    </QueryClientProvider>
  )
}

function answer(data: unknown) {
  http.get.mockResolvedValue({ data: { status: 'success', data } })
}

describe('Not Traded Signals page', () => {
  beforeEach(() => {
    http.get.mockReset()
    window.history.pushState({}, '', '/logs/not-traded?day=2026-11-30')
  })

  it('lists a group with its count and a distinct badge for a failed order', async () => {
    answer(day())
    renderPage()
    expect(await screen.findByText('PAGEIND')).toBeInTheDocument()
    expect(screen.getByText('2 rows')).toBeInTheDocument()
    expect(screen.getByText('Declined')).toBeInTheDocument()
    expect(screen.getByText('Not confirmed')).toBeInTheDocument()
    expect(screen.getByText(/3 not traded of 73 signals on 2026-11-30/)).toBeInTheDocument()
  })

  it('asks the server for the chosen day', async () => {
    answer(day())
    renderPage()
    await screen.findByText('PAGEIND')
    expect(http.get).toHaveBeenCalledWith('/api/ops/not-traded', {
      params: { day: '2026-11-30' },
    })
  })

  it('keeps the row ids and signal ids one click away', async () => {
    answer(day())
    renderPage()
    await screen.findByText('PAGEIND')
    expect(screen.queryByText(/BTO290/)).not.toBeInTheDocument()
    fireEvent.click(screen.getAllByLabelText('Show details')[0])
    expect(await screen.findByText(/5443, 5444/)).toBeInTheDocument()
    expect(screen.getByText(/BTO290, BTO3e8/)).toBeInTheDocument()
  })

  it('says so when a day has nothing, only when the log was read', async () => {
    answer(day({ rows: [], totals: { ...day().totals, not_traded_rows: 0, signals_total: 70 } }))
    renderPage()
    expect(
      await screen.findByText('No signals were declined or failed on this day.')
    ).toBeInTheDocument()
  })

  it('does not call an unreadable log an empty day', async () => {
    answer(
      day({
        available: false,
        unavailable_reason: 'missing_file',
        rows: [],
        totals: { ...day().totals, signals_total: 0, not_traded_rows: 0 },
      })
    )
    renderPage()
    expect(await screen.findByText(/signal log could not be read/)).toBeInTheDocument()
    expect(
      screen.queryByText('No signals were declined or failed on this day.')
    ).not.toBeInTheDocument()
    expect(screen.queryByText(/not traded of/)).not.toBeInTheDocument()
  })

  it('shows the plain server message when the request fails', async () => {
    http.get.mockRejectedValue({
      response: { data: { message: 'Pick a day in the form YYYY-MM-DD.' } },
    })
    renderPage()
    await waitFor(() =>
      expect(screen.getByText('Pick a day in the form YYYY-MM-DD.')).toBeInTheDocument()
    )
  })

  it('warns when the day was cut at the row limit', async () => {
    answer(day({ truncated: true }))
    renderPage()
    expect(await screen.findByText(/more than 500 rows/)).toBeInTheDocument()
  })

  it('says the Reason filter only covers the rows shown when the day was cut', async () => {
    answer(day({ truncated: true }))
    renderPage()
    expect(
      await screen.findByText(/Reason filter only applies to the rows shown/)
    ).toBeInTheDocument()
  })
})
