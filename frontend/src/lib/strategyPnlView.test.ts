import { describe, expect, it } from 'vitest'
import {
  basisFromCounts,
  estimateNoteText,
  estSuffix,
  preliminaryText,
  chargesLabel,
  chargesSourceSentence,
  edgeShortLabel,
  exclusionText,
  fmtDuration,
  fmtR,
  knownChargesWord,
  netCoverageText,
  netLabel,
  sampleText,
} from './strategyPnlView'

describe('fmtDuration', () => {
  it('shows an em dash when unknown', () => {
    expect(fmtDuration(null)).toBe('—')
    expect(fmtDuration(undefined)).toBe('—')
  })
  it('formats minutes, hours and days', () => {
    expect(fmtDuration(0)).toBe('0m')
    expect(fmtDuration(42)).toBe('42m')
    expect(fmtDuration(59.6)).toBe('1h 00m')
    expect(fmtDuration(125)).toBe('2h 05m')
    expect(fmtDuration(1439)).toBe('23h 59m')
    expect(fmtDuration(1440 + 180)).toBe('1d 3h')
  })
})

describe('edge labels and fmtR', () => {
  it('maps verdicts to short labels', () => {
    expect(edgeShortLabel('positive_supported')).toBe('Supported')
    expect(edgeShortLabel('positive_inconclusive')).toBe('Positive, unproven')
    expect(edgeShortLabel('negative')).toBe('Negative')
    expect(edgeShortLabel('inconclusive')).toBe('Unclear')
    expect(edgeShortLabel(undefined)).toBe('Too few trades')
  })
  it('formats R with a sign', () => {
    expect(fmtR(1.5)).toBe('+1.50R')
    expect(fmtR(-0.25)).toBe('-0.25R')
    expect(fmtR(null)).toBe('—')
  })
})

describe('charges labels', () => {
  it('names the basis of the charges taken off', () => {
    expect(chargesLabel({ charges_basis: 'recorded' })).toBe('Charges (recorded)')
    expect(netLabel({ charges_basis: 'recorded' })).toBe('Net P&L (after recorded charges)')
    expect(chargesLabel({ charges_basis: 'estimated' })).toBe('Est. charges')
    expect(chargesLabel({})).toBe('Est. charges')
    expect(
      netLabel({ charges_basis: 'mixed', charges_recorded_legs: 2, charges_total_legs: 5 })
    ).toBe('Net P&L (after charges, 2 of 5 recorded)')
  })

  it('shows the sample next to a verdict', () => {
    expect(sampleText({ trades: 1, trades_total: 1, sessions: 1 })).toBe('1 trade, 1 session')
    expect(sampleText({ trades: 4, trades_total: 6, sessions: 2 })).toBe(
      '4 of 6 trades assessed, 2 sessions'
    )
  })

  it('never calls unknown charges estimated, and counts only recorded legs as recorded', () => {
    const partial = basisFromCounts(2, 0, 3)
    expect(partial).toEqual({
      charges_basis: 'partial',
      charges_recorded_legs: 2,
      charges_estimated_legs: 0,
      charges_unknown_legs: 3,
      charges_total_legs: 5,
      // added with the typical-estimate state; the original keys are unchanged
      charges_typical_estimate_legs: 0,
      charges_include_estimate: false,
    })
    expect(chargesLabel(partial)).toBe('Charges (2 of 5 recorded)')
    expect(netLabel(partial)).toBe('Net P&L (after recorded charges, 2 of 5 recorded)')
    expect(knownChargesWord(partial)).toBe('recorded')
    const unknown = basisFromCounts(0, 0, 4)
    expect(unknown.charges_basis).toBe('unknown')
    expect(chargesLabel(unknown)).toBe('Charges (not recorded)')
    expect(basisFromCounts(0, 3, 0).charges_basis).toBe('estimated')
    expect(knownChargesWord({ charges_basis: 'estimated' })).toBe('estimated')
    expect(basisFromCounts(3, 0, 0).charges_basis).toBe('recorded')
    expect(basisFromCounts(1, 2, 0).charges_basis).toBe('mixed')
  })

  it('says why trades were left out of a verdict', () => {
    expect(exclusionText(null)).toBe('')
    expect(
      exclusionText({
        unknown_charge_trades: 5,
        incomplete_session_trades: 3,
        policy_allocated_session_trades: 0,
        incomplete_sessions: 1,
        policy_allocated_sessions: 0,
      })
    ).toBe('Left out: 5 with charges not recorded; 3 in 1 incomplete sessions.')
  })
})

describe('charge wording follows the cost basis', () => {
  it('names recorded charges as recorded and estimates as estimates', () => {
    const recorded = basisFromCounts(88, 0, 0)
    expect(chargesSourceSentence(recorded)).toBe('Charges are the amounts recorded for each trade.')
    expect(chargesSourceSentence(basisFromCounts(0, 5, 0))).toMatch(/^Charges are estimates/)
    expect(chargesSourceSentence(basisFromCounts(288, 0, 2244))).toMatch(
      /recorded for 288 of 2532 trade legs; legs with an unknown charge are left out/
    )
    expect(netCoverageText(recorded, { costed: 88, total: 88 })).toBe(
      'All figures are after recorded charges.'
    )
    expect(netCoverageText(recorded, undefined)).not.toMatch(/estimated/)
  })

  it('states the sample when only some trades have a known charge', () => {
    const partial = basisFromCounts(288, 0, 2244)
    expect(netCoverageText(partial, { costed: 288, total: 2532 })).toMatch(
      /^Computed on the 288 of 2532 trades with recorded charges/
    )
  })
})

describe('estimated typical charges', () => {
  it('keeps recorded, estimated and unknown separate and labels est.', () => {
    const mixed = basisFromCounts(449, 0, 0, 2389)
    expect(mixed.charges_basis).toBe('mixed')
    expect(mixed.charges_include_estimate).toBe(true)
    expect(netLabel(mixed)).toBe('Net P&L (after charges, est.: 2389 of 2838 legs estimated)')
    expect(chargesLabel(mixed)).toBe('Charges (449 of 2838 recorded, rest est.)')
    expect(estSuffix(mixed)).toBe(' est.')
    expect(chargesSourceSentence(mixed)).toMatch(/typical Sandbox charge rates.*actual may differ/)
    const all = basisFromCounts(0, 0, 0, 5)
    expect(all.charges_basis).toBe('estimated_typical')
    expect(chargesSourceSentence(all)).toMatch(/all 5 trade legs; actual may differ/)
    expect(estSuffix(basisFromCounts(3, 0, 0))).toBe('')
    // the est. tag appears once in a net label, never repeated
    const tagCount = (s: string) => (s.match(/\best\./g) ?? []).length
    expect(netLabel(all)).toBe('Net P&L (after est. charges)')
    expect(tagCount(netLabel(all))).toBe(1)
    expect(tagCount(netLabel(mixed))).toBe(1)
    // unknown legs stay unknown even when other legs are estimated
    expect(basisFromCounts(1, 0, 2, 3).charges_basis).toBe('partial')
  })

  it('states the estimated date range and basis in the page note', () => {
    const text = estimateNoteText({
      legs: 2389,
      total_legs: 2838,
      exact_legs: 449,
      unknown_legs: 0,
      first_date: '2026-09-08',
      last_date: '2026-12-04',
      text: '',
    })
    expect(text).toMatch(/2389 of 2838 trade legs/)
    expect(text).toMatch(/typical Sandbox charge rates; actual may differ/)
    expect(text).toMatch(/08 Sep\w* 2026 to 04 Dec 2026/)
    expect(estimateNoteText(null)).toBe('')
  })

  it('shows a preliminary value with its label, or the reason, never inf or NaN', () => {
    expect(
      preliminaryText(1.234, 'Preliminary, 8 sessions, not evidence of an edge', null)
    ).toEqual({
      value: '1.23',
      hint: 'Preliminary, 8 sessions, not evidence of an edge',
    })
    expect(preliminaryText(null, null, 'daily results do not vary').value).toBe('—')
    expect(preliminaryText(null, null, 'daily results do not vary').hint).toMatch(/do not vary/)
    expect(preliminaryText(Number.POSITIVE_INFINITY, null, null).value).toBe('—')
    expect(preliminaryText(Number.NaN, null, null).value).toBe('—')
  })
})
