import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@/test/test-utils'
import fixture from './__fixtures__/strategyEvaluation.json'

const evaluation = vi.fn()

vi.mock('@/api/strategyPnl', () => ({
  strategyPnlApi: { evaluation: (...a: unknown[]) => evaluation(...a) },
}))

const { EVALUATION_DISCLAIMER, StrategyEvaluationCard } = await import('./StrategyEvaluationCard')

// The two real strategies come from the backend fixture. Variants below change only the fields
// under test.
type Row = (typeof fixture.modes.analyze.strategies)[number]
const [mixedRow, weakRow] = fixture.modes.analyze.strategies as Row[]

function block(mode: 'analyze' | 'live', rows: unknown[]) {
  return {
    mode,
    mode_label: mode === 'analyze' ? 'Sandbox' : 'Live',
    note: null,
    strategies: rows,
  }
}

function asMode(row: Row, mode: 'analyze' | 'live'): Row {
  return { ...row, mode, mode_label: mode === 'analyze' ? 'Sandbox' : 'Live' }
}

function response(modes: Record<string, unknown>, mode = 'analyze') {
  return { ...fixture, mode, modes }
}

function renderCard(props: Record<string, unknown> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <StrategyEvaluationCard period="30d" clientMode="analyze" {...props} />
    </QueryClientProvider>
  )
}

beforeEach(() => vi.clearAllMocks())

describe('StrategyEvaluationCard', () => {
  it('renders a Sandbox scorecard row with score, verdict, confidence and sample', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [mixedRow]) }))
    renderCard()
    const row = within(await screen.findByTestId('evaluation-row-analyze-BREAKINGTRADE-RI'))
    expect(row.getByText('50')).toBeInTheDocument()
    expect(row.getByText('Mixed')).toBeInTheDocument()
    expect(row.getByText('Limited')).toBeInTheDocument()
    expect(row.getByText('47 trades / 13 sessions')).toBeInTheDocument()
    expect(row.getByTestId('evaluation-component-profitability')).toHaveTextContent(
      '12 of 30 points'
    )
    expect(screen.getByText(EVALUATION_DISCLAIMER, { exact: false })).toBeInTheDocument()
    expect(evaluation.mock.calls[0][0]).toBe('analyze')
  })

  it('renders a Live scorecard when the app is in Live', async () => {
    evaluation.mockResolvedValue(
      response({ live: block('live', [asMode(weakRow, 'live')]) }, 'live')
    )
    renderCard({ clientMode: 'live' })
    expect(await screen.findByTestId('evaluation-panel-live')).toBeInTheDocument()
    expect(screen.queryByTestId('evaluation-panel-analyze')).toBeNull()
    expect(evaluation.mock.calls[0][0]).toBe('live')
  })

  it('shows two separate panels for Both and no combined total', async () => {
    evaluation.mockResolvedValue(
      response(
        {
          analyze: block('analyze', [mixedRow]),
          live: block('live', [asMode(weakRow, 'live')]),
        },
        'both'
      )
    )
    renderCard()
    await screen.findByTestId('evaluation-panel-analyze')
    fireEvent.click(screen.getByRole('button', { name: 'Both' }))
    await waitFor(() =>
      expect(evaluation).toHaveBeenLastCalledWith('both', '30d', undefined, undefined)
    )
    const sandbox = await screen.findByTestId('evaluation-panel-analyze')
    const live = screen.getByTestId('evaluation-panel-live')
    expect(sandbox).not.toBe(live)
    expect(within(sandbox).getByRole('heading', { name: 'Sandbox' })).toBeInTheDocument()
    expect(within(live).getByRole('heading', { name: 'Live' })).toBeInTheDocument()
    expect(within(sandbox).queryByText('BREAKINGTRADE-RI')).toBeInTheDocument()
    expect(within(live).queryByText('BREAKINGTRADE-RI')).toBeNull()
    expect(screen.queryByText(/combined total|overall total|total score/i)).toBeNull()
  })

  it('does not combine: the only mention of combining says never', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [mixedRow]) }))
    renderCard()
    await screen.findByTestId('evaluation-panel-analyze')
    expect(screen.getAllByText(/never combined/).length).toBe(1)
  })

  it('states that the scorecard mode is independent only when it differs from the app mode', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [mixedRow]) }))
    renderCard()
    await screen.findByTestId('evaluation-panel-analyze')
    expect(screen.queryByTestId('evaluation-mode-note')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Live' }))
    expect(await screen.findByTestId('evaluation-mode-note')).toHaveTextContent(
      'Scorecard mode is independent of the app mode toggle.'
    )
  })

  it('says Not assessed with the trade count for a strategy under 10 trades', async () => {
    const thin = {
      ...weakRow,
      total: null,
      verdict: 'Not assessed',
      score_verdict: null,
      confidence: 'Not assessed',
      sample: { ...weakRow.sample, trades: 6, own_sessions: 3 },
    }
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [thin]) }))
    renderCard()
    const row = within(await screen.findByTestId('evaluation-row-analyze-ORB-PY'))
    expect(row.getByText('Not assessed: fewer than 10 trades (6)')).toBeInTheDocument()
    expect(row.queryByTestId('evaluation-component-profitability')).toBeNull()
  })

  it('shows a visible note when the verdict was capped', async () => {
    const capped = {
      ...mixedRow,
      score_verdict: 'Strong',
      verdict: 'Mixed',
      caps: ['This strategy traded on fewer than 20 sessions (13) in this mode.'],
    }
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [capped]) }))
    renderCard()
    expect(
      await screen.findByText(
        'Capped at Mixed: This strategy traded on fewer than 20 sessions (13) in this mode.'
      )
    ).toBeInTheDocument()
  })

  it('does not call a verdict capped when the score already gives it', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [mixedRow]) }))
    renderCard()
    await screen.findByTestId('evaluation-row-analyze-BREAKINGTRADE-RI')
    expect(screen.queryByText(/^Capped at/)).toBeNull()
  })

  it('labels a rescaled component with the points it could be given', async () => {
    const rescaled = {
      ...mixedRow,
      components: mixedRow.components.map((c) =>
        c.name === 'execution'
          ? { ...c, points: 12, max: 15, available_points: 10, rescaled: true, status: 'rescaled' }
          : c
      ),
    }
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [rescaled]) }))
    renderCard()
    const bar = await screen.findByTestId('evaluation-component-execution')
    expect(bar).toHaveTextContent('12 of 15 points (from 10 assessed)')
  })

  it('shows the detail with sub-inputs, the basis and an Unverified marker', async () => {
    const live = asMode(mixedRow, 'live')
    live.components = live.components.map((c) =>
      c.name === 'execution'
        ? {
            ...c,
            sub_inputs: c.sub_inputs.map((s, i) => (i === 0 ? { ...s, unverified: true } : s)),
          }
        : c
    )
    evaluation.mockResolvedValue(response({ live: block('live', [live]) }, 'live'))
    renderCard({ clientMode: 'live' })
    fireEvent.click(
      await screen.findByRole('button', { name: 'Show details for BREAKINGTRADE-RI' })
    )
    const detail = within(screen.getByTestId('evaluation-detail-live-BREAKINGTRADE-RI'))
    expect(detail.getByText(/Net profit factor: 1.06/)).toBeInTheDocument()
    expect(detail.getByText('Unverified')).toBeInTheDocument()
    expect(detail.getByText('Basis: net after estimated charges.')).toBeInTheDocument()
    expect(detail.getByText('Strengths')).toBeInTheDocument()
    expect(detail.getByText('Concerns')).toBeInTheDocument()
  })

  it('warns about a short window', async () => {
    const short = {
      ...mixedRow,
      sample: { ...mixedRow.sample, window: { ...mixedRow.sample.window, short: true } },
    }
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [short]) }))
    renderCard()
    expect(await screen.findByText(/Short window/)).toBeInTheDocument()
  })

  it('passes a preset period to the API', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [mixedRow]) }))
    renderCard({ period: '90d' })
    await screen.findByTestId('evaluation-panel-analyze')
    expect(evaluation).toHaveBeenCalledWith('analyze', '90d', undefined, undefined)
  })

  it('passes custom start and end to the API', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', [mixedRow]) }))
    const range = { start: '2026-11-03', end: '2026-11-20' }
    renderCard({ period: 'custom', range })
    await screen.findByTestId('evaluation-panel-analyze')
    expect(evaluation).toHaveBeenCalledWith('analyze', 'custom', range, undefined)
  })

  it('shows an empty state when nothing was traded', async () => {
    evaluation.mockResolvedValue(response({ analyze: block('analyze', []) }))
    renderCard()
    expect(await screen.findByText('No Sandbox trades to score')).toBeInTheDocument()
  })

  it('shows the message without any status code on an error', async () => {
    evaluation.mockResolvedValue({
      status: 'error',
      message: 'Could not build the strategy evaluation. Try again in a moment.',
    })
    renderCard()
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(
      'Could not build the strategy evaluation. Try again in a moment.'
    )
    expect(alert.textContent).not.toMatch(/\b[1-5]\d\d\b|HTTP|status/i)
  })

  it('falls back to a plain message when the request fails outright', async () => {
    evaluation.mockRejectedValue(new Error('Request failed with status code 500'))
    renderCard()
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Could not load the strategy scorecard. Please try again.')
    expect(alert.textContent).not.toMatch(/500|status/i)
  })
})
