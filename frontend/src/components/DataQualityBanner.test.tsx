import { render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { DataQuality, DataQualitySession, DataQualityStrategy } from '@/api/strategyPnl'
import { DataQualityBanner, sessionSummary } from './DataQualityBanner'

const session = (o: Partial<DataQualitySession>): DataQualitySession => ({
  session: '2026-12-09',
  reliability: 'tag-verified',
  reasons: [],
  in_default_window: true,
  gross: -532.4,
  pnl_tag_verified: -532.4,
  pnl_single_holder: 0,
  pnl_policy_allocated: 0,
  legs: 1,
  executions_complete: true,
  attribution_basis: 'tag-verified',
  unresolved_count: 0,
  unresolved_rupees: 0,
  fills: 2,
  unknown_charge_fills: 0,
  known_charges: 40,
  net: -572.4,
  charges_note: null,
  ...o,
})

const charges = {
  basis: 'sandbox_recorded',
  fills: 2,
  unknown_fills: 0,
  unknown_share: 0,
  known_charges: 40,
  net: -572.4 as number | null,
  net_note: null as string | null,
}

const clean: DataQualityStrategy = {
  strategy: 'ORB-PY',
  session_counts: {
    'tag-verified': 1,
    'single-holder': 0,
    'policy-allocated': 0,
    'incomplete-or-integrity': 0,
  },
  sessions_total: 1,
  fully_reliable_sessions: 1,
  outside_default_window_sessions: 0,
  gross: -532.4,
  pnl_tag_verified: -532.4,
  pnl_single_holder: 0,
  pnl_policy_allocated: 0,
  incomplete_sessions: [],
  unresolved: { count: 0, rupees: 0 },
  policy_allocation: { rupees: 0, legs: 0, share_of_legs: 0, label: 'policy' },
  integrity_exceptions: [],
  charges,
  sessions: [session({})],
}

const mixed: DataQualityStrategy = {
  ...clean,
  strategy: 'BREAKOUT',
  session_counts: {
    'tag-verified': 1,
    'single-holder': 0,
    'policy-allocated': 1,
    'incomplete-or-integrity': 1,
  },
  sessions_total: 3,
  fully_reliable_sessions: 1,
  outside_default_window_sessions: 1,
  pnl_policy_allocated: 580.5,
  charges: { ...charges, unknown_fills: 8, net: null, net_note: 'net n/a (charges unknown)' },
  sessions: [
    session({
      session: '2026-09-17',
      reliability: 'incomplete-or-integrity',
      reasons: ['overfill', 'missing-execution'],
      in_default_window: false,
      net: null,
      unknown_charge_fills: 3,
      charges_note: 'net n/a (charges unknown)',
    }),
    session({
      session: '2026-12-02',
      reliability: 'policy-allocated',
      pnl_policy_allocated: 580.5,
      net: null,
      charges_note: 'net n/a (charges unknown)',
    }),
    session({}),
  ],
}

const quality = (strategies: DataQualityStrategy[]): DataQuality => ({
  source: 'fill-derived',
  mode: 'analyze',
  start: '2026-09-17',
  end: '2026-12-09',
  default_evaluation_start: '2026-09-25',
  strategies,
})

describe('DataQualityBanner', () => {
  it('renders nothing without the block (flag off, live mode)', () => {
    const { container } = render(<DataQualityBanner />)
    expect(container).toBeEmptyDOMElement()
  })

  it('labels the source and shows a clean strategy as tag-verified sessions, no warning', () => {
    render(<DataQualityBanner quality={quality([clean])} />)
    expect(screen.getByText(/Source: Sandbox fills/)).toBeInTheDocument()
    expect(screen.queryByText(/paper/i)).not.toBeInTheDocument()
    expect(screen.getByText(/1 session with fills: 1 tag-verified/)).toBeInTheDocument()
    expect(screen.queryByText(/not fully reliable/)).not.toBeInTheDocument()
  })

  it('shows one category per session with reason chips and the outside-window mark', () => {
    render(<DataQualityBanner quality={quality([mixed])} />)
    const old = within(screen.getByTestId('dq-session-2026-09-17'))
    expect(old.getByText('incomplete / integrity')).toBeInTheDocument()
    expect(old.getByText('overfill')).toBeInTheDocument()
    expect(old.getByText('missing-execution')).toBeInTheDocument()
    expect(old.getByText('outside default evaluation window')).toBeInTheDocument()
    expect(old.getByText('net n/a (charges unknown)')).toBeInTheDocument()
    const pol = within(screen.getByTestId('dq-session-2026-12-02'))
    expect(pol.getByText('policy-allocated (not proven)')).toBeInTheDocument()
    expect(pol.getByText(/policy Rs 580.50/)).toBeInTheDocument()
    const ok = within(screen.getByTestId('dq-session-2026-12-09'))
    expect(ok.getByText('tag-verified')).toBeInTheDocument()
    expect(ok.getByText(/net Rs -572.40/)).toBeInTheDocument()
  })

  it('summarises session counts per category instead of a blanket badge', () => {
    expect(sessionSummary(mixed)).toBe(
      '3 sessions with fills: 1 tag-verified, 1 policy-allocated (not proven), 1 incomplete / integrity'
    )
  })
})

describe('DataQualityBanner integrity exceptions', () => {
  const withLate: DataQualityStrategy = {
    ...clean,
    strategy: 'EVWAP-EARLY-PY',
    session_counts: { ...clean.session_counts, 'tag-verified': 0, 'incomplete-or-integrity': 2 },
    sessions_total: 2,
    fully_reliable_sessions: 0,
    integrity_exceptions: [
      {
        kind: 'late_or_unintended_execution',
        category: 'late_or_unintended_execution',
        session: '2026-10-14',
        symbol: 'HINDALCO',
        detail: 'protective order SELL 319; unintended qty 319',
        headline: 'counted',
        pnl_headline: -374.1,
        pnl_alternative: -151.35,
        order_ids: ['26101458462036'],
      },
      {
        kind: 'duplicate_suspect',
        category: 'duplicate_order_or_execution',
        session: '2026-09-24',
        symbol: 'TCS',
        detail: '2 identical SELL 50 orders',
        headline: 'counted',
        pnl_headline: -4113.2,
        pnl_alternative: 1.5,
        order_ids: ['a', 'b'],
      },
    ],
    sessions: [
      session({
        session: '2026-09-24',
        reliability: 'incomplete-or-integrity',
        reasons: ['quarantined', 'duplicate-suspect', 'late-or-unintended'],
        in_default_window: false,
      }),
      session({
        session: '2026-10-14',
        reliability: 'incomplete-or-integrity',
        reasons: ['late-or-unintended'],
      }),
    ],
  }

  it('shows quarantine, duplicate and late chips per session', () => {
    render(<DataQualityBanner quality={quality([withLate])} />)
    const q = within(screen.getByTestId('dq-session-2026-09-24'))
    expect(q.getByText('quarantined')).toBeInTheDocument()
    expect(q.getByText('duplicate-suspect')).toBeInTheDocument()
    expect(q.getByText('late-or-unintended')).toBeInTheDocument()
    const l = within(screen.getByTestId('dq-session-2026-10-14'))
    expect(l.getByText('late-or-unintended')).toBeInTheDocument()
  })

  it('lists each exception with headline and alternative side by side', () => {
    render(<DataQualityBanner quality={quality([withLate])} />)
    const late = screen.getByTestId('dq-exception-late_or_unintended_execution-2026-10-14')
    expect(late).toHaveTextContent('headline (counted) Rs -374.10, alternative Rs -151.35')
    expect(late).toHaveTextContent('26101458462036')
    const dup = screen.getByTestId('dq-exception-duplicate_suspect-2026-09-24')
    expect(dup).toHaveTextContent('alternative Rs 1.50')
  })
})

describe('DataQualityBanner estimated charges', () => {
  it('marks net est. and explains the basis when fills used typical charge rates', () => {
    const strategy = {
      strategy: 'ORB',
      session_counts: {
        'tag-verified': 1,
        'single-holder': 0,
        'policy-allocated': 0,
        'incomplete-or-integrity': 0,
      },
      sessions_total: 1,
      fully_reliable_sessions: 1,
      outside_default_window_sessions: 0,
      gross: 100,
      pnl_tag_verified: 100,
      pnl_single_holder: 0,
      pnl_policy_allocated: 0,
      incomplete_sessions: [],
      unresolved: { count: 0, rupees: 0 },
      policy_allocation: { rupees: 0, legs: 0, share_of_legs: 0, label: '' },
      integrity_exceptions: [],
      charges: {
        basis: 'sandbox_recorded',
        fills: 4,
        unknown_fills: 0,
        unknown_share: 0,
        estimated_fills: 4,
        estimated_charges: 40,
        known_charges: 40,
        net: 60,
        net_note: null,
      },
      sessions: [
        {
          session: '2026-10-21',
          reliability: 'tag-verified',
          reasons: [],
          in_default_window: true,
          gross: 100,
          pnl_tag_verified: 100,
          pnl_single_holder: 0,
          pnl_policy_allocated: 0,
          legs: 2,
          executions_complete: true,
          attribution_basis: 'tag',
          unresolved_count: 0,
          unresolved_rupees: 0,
          fills: 4,
          unknown_charge_fills: 0,
          estimated_charge_fills: 4,
          known_charges: 40,
          net: 60,
          charges_note: null,
        },
      ],
    }
    render(
      <DataQualityBanner
        quality={
          {
            source: 'fill-derived',
            mode: 'analyze',
            start: '2026-10-21',
            end: '2026-10-21',
            default_evaluation_start: '2026-09-25',
            strategies: [strategy],
          } as never
        }
      />
    )
    expect(screen.getByTestId('dq-estimate-note')).toHaveTextContent('actual may differ')
    expect(screen.getByTestId('dq-session-2026-10-21')).toHaveTextContent('est.')
    expect(screen.getByTestId('data-quality-ORB')).toHaveTextContent('est.')
  })
})
