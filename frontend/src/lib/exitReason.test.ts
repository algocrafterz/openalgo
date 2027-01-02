import { describe, expect, it } from 'vitest'
import { exitReason } from './exitReason'

describe('exitReason', () => {
  it('labels the bad-fill close with slippage in R and full detail', () => {
    const v = exitReason({
      exit_types: ['BAD_FILL_CLOSE'],
      exit_class: 'BAD_FILL_CLOSE',
      exit_cause: 'ENTRY_REJECTED_SLIPPAGE',
      exit_detail: 'fill 4295.00 slipped 0.73R from signal 4309.80 (max 0.50R) - auto-closed',
      signal_price: 4309.8,
      slippage_r: 0.7326732673267483,
    })
    expect(v.label).toBe('Bad fill (slipped 0.73R)')
    expect(v.title).toContain('ENTRY_REJECTED_SLIPPAGE')
    expect(v.title).toContain('Signal price: 4309.80')
    expect(v.title).toContain('max 0.50R')
  })
  it('labels a TP overshoot bad fill', () => {
    expect(
      exitReason({ exit_types: ['BAD_FILL_CLOSE'], exit_cause: 'ENTRY_REJECTED_TP_OVERSHOT' }).label
    ).toBe('Bad fill (TP overshot)')
  })
  it('maps every exit type present in the data', () => {
    const expected: Record<string, string> = {
      TRAILING_STOP: 'Trailing stop',
      'NO-PROGRESS': 'No progress',
      SL: 'SL',
      TIME: 'Time exit',
      TP1: 'TP1',
      'TP1.5': 'TP1.5',
      TP2: 'TP2',
      TP3: 'TP3',
      SQUAREOFF: 'EOD',
      RECONCILED: 'Reconciled',
      INITIAL_STOP_SAFETY: 'Safety stop',
      EXIT: 'Exit',
    }
    for (const [raw, label] of Object.entries(expected)) {
      const v = exitReason({ exit_types: [raw] })
      expect(v.label).toBe(label)
      expect(v.known).toBe(true)
    }
  })
  it('joins several exit types', () => {
    expect(exitReason({ exit_types: ['TP1', 'SL'] }).label).toBe('TP1 + SL')
  })
  it('falls back to the raw value for an unknown type', () => {
    const v = exitReason({ exit_types: ['WEIRD_NEW'] })
    expect(v.label).toBe('WEIRD_NEW')
    expect(v.known).toBe(false)
  })
  it('shows a dash when nothing is recorded', () => {
    expect(exitReason({}).label).toBe('\u2014')
    expect(exitReason({ exit_types: [] }).known).toBe(false)
  })
})
