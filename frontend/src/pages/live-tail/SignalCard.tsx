import { ChevronDown, ChevronRight } from 'lucide-react'
import { useState } from 'react'
import type { ChipCode, LiveTailData, LiveTailPosition, LiveTailSignal } from '@/api/liveTail'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { fmt, money, pnlClass, signed } from './format'

const GRADE_STYLE: Record<string, string> = {
  A: 'bg-green-600 text-white border-green-700',
  B: 'bg-amber-500 text-white border-amber-600',
  C: 'bg-muted text-muted-foreground border-border',
}

export function GradeBadge({
  grade,
  mult,
  gradedAt,
}: {
  grade: string | null
  mult: number
  gradedAt?: string | null
}) {
  const at = gradedAt?.slice(11, 16)
  return (
    <span
      className={`inline-flex min-w-[2.5rem] flex-col items-center rounded border px-1.5 py-0.5 font-bold text-sm leading-tight ${GRADE_STYLE[grade ?? ''] ?? GRADE_STYLE.C}`}
      title={
        grade
          ? `Grade ${grade}: ${Math.round(mult * 100)}% of the computed size. Decided once when the tail formed${at ? ` (${at})` : ''}; it never changes.`
          : 'Waiting for the engine to decide this tail; the grade is frozen once it does.'
      }
    >
      {grade ?? '?'}
      <span className="font-normal text-[10px]">
        {grade ? `${Math.round(mult * 100)}%` : 'wait'}
      </span>
    </span>
  )
}

function paperLine(s: LiveTailSignal): string {
  const p = s.paper
  if (!p) return 'no paper record'
  if (p.status === 'skipped') return `PAPER: not taken - ${p.reason ?? 'skipped'}`
  if (p.status === 'declined' || p.status === 'timeout')
    return `PAPER: ${p.status} - ${p.reason ?? ''}`
  if (p.status === 'not_recorded') return 'PAPER: no trade row found'
  const base = `PAPER: taken @ ${fmt(p.entry_fill)} x ${p.qty ?? '-'}`
  if (!p.closed && p.exit_fill == null) return `${base}, still open / no exit recorded`
  return `${base}, exit ${fmt(p.exit_fill)} (${p.exit_reason ?? '?'}), P&L ${signed(p.pnl, 0)} Rs = ${signed(p.r)}R`
}

interface Props {
  s: LiveTailSignal
  data: LiveTailData
  busy: boolean
  override: boolean
  onOverride: (v: boolean) => void
  onPlace: (s: LiveTailSignal) => void
}

export function SignalCard({ s, data, busy, override, onOverride, onPlace }: Props) {
  const [open, setOpen] = useState(false)
  const live = data.state.mode === 'LIVE'
  const queued = s.decision === 'queued'
  const isC = s.grade === 'C'
  const blocks = [...data.state.blocks, ...s.block_reasons].map((b) => b.message).join(' ')
  const canPlace = override && isC ? !!s.placeable_if_override : s.placeable
  const shownQty = override && isC ? (s.qty_if_override ?? 0) : s.qty
  const shownMult = override && isC ? (s.size_mult_if_override ?? 0) : s.size_mult
  const dim = queued && isC && !override
  const tone = !queued ? 'opacity-60' : dim ? 'opacity-60' : ''
  const accent =
    queued && s.grade === 'A'
      ? 'border-l-4 border-l-green-600 bg-green-50/40 dark:bg-green-950/20'
      : ''

  return (
    <div className={`rounded-md border p-2 ${accent} ${tone}`}>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
        <button
          type="button"
          className="text-muted-foreground"
          onClick={() => setOpen((o) => !o)}
          aria-expanded={open}
          aria-label="Toggle details"
        >
          {open ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
        </button>
        <GradeBadge grade={s.grade} mult={queued ? s.size_mult : 0} gradedAt={s.grade_emitted_at} />
        <div className="min-w-[9rem]">
          <span className="font-semibold">{s.symbol}</span>{' '}
          <Badge variant={s.action === 'BUY' ? 'default' : 'destructive'}>{s.action}</Badge>{' '}
          <Badge variant="outline">TPO {s.tpo ?? '?'}</Badge>
          <div className="text-muted-foreground text-xs">{s.seen_at?.slice(11, 16)}</div>
        </div>
        <div className="min-w-[5rem] text-xs">
          <div className="text-muted-foreground">status</div>
          <div className="font-medium">
            {!queued
              ? 'Skipped'
              : s.trade
                ? `${s.trade.mode === 'LIVE' ? 'LIVE' : 'DRY'} ${s.trade.status}`
                : s.paper?.status === 'declined'
                  ? 'Paper declined'
                  : 'Queued'}
          </div>
        </div>
        {queued && (
          <>
            <Num label="entry / limit" v={`${fmt(s.plan.entry)} / ${fmt(s.limit_price)}`} />
            <Num label="SL" v={fmt(s.plan.sl)} />
            <Num label="TP1" v={fmt(s.plan.tp1)} />
            {!s.view_only && <Num label="qty" v={shownQty ? String(shownQty) : '-'} bold />}
            {!s.view_only && (
              <Num
                label="risk Rs"
                v={shownQty && s.sl_distance ? fmt(shownQty * s.sl_distance, 0) : '-'}
              />
            )}
            <Num label="R to TP1" v={fmt(s.r_multiple)} />
            {!s.view_only && (
              <Num
                label="drift R"
                v={`${signed(s.drift_r)}${s.drift_flag ? ' far' : ''}`}
                cls={s.drift_flag ? 'font-semibold text-red-600' : ''}
              />
            )}
          </>
        )}
        <div className="ml-auto flex items-center gap-2">
          {s.view_only ? (
            <span className="text-muted-foreground text-xs">view only</span>
          ) : !queued ? (
            <span className="max-w-[18rem] text-muted-foreground text-xs">
              {s.reason ?? 'no reason'}
            </span>
          ) : (
            <>
              {isC && s.placeable_if_override && (
                <label className="flex items-center gap-1 text-xs">
                  <input
                    type="checkbox"
                    checked={override}
                    onChange={(e) => onOverride(e.target.checked)}
                  />
                  override ({Math.round((s.size_mult_if_override ?? 0) * 100)}%)
                </label>
              )}
              <Button
                size="sm"
                variant={s.action === 'BUY' ? 'default' : 'destructive'}
                disabled={!canPlace || busy || !!s.live_order}
                title={canPlace ? '' : blocks}
                onClick={() => onPlace(s)}
              >
                {s.action} {shownQty || ''} {live ? 'LIVE' : 'DRY'}
                {shownMult > 0 && shownMult < 1 ? ` (${Math.round(shownMult * 100)}%)` : ''}
              </Button>
            </>
          )}
        </div>
      </div>
      <div className="mt-1 flex flex-wrap gap-1">
        {s.grade_reasons.map((r) => (
          <span
            key={r.code}
            title={`${r.points > 0 ? '+' : ''}${r.points}`}
            className={`rounded px-1.5 py-0.5 text-[11px] ${
              r.points > 0
                ? 'bg-green-100 text-green-800 dark:bg-green-950 dark:text-green-300'
                : r.points < 0
                  ? 'bg-red-100 text-red-800 dark:bg-red-950 dark:text-red-300'
                  : 'bg-muted text-muted-foreground'
            }`}
          >
            {r.points > 0 ? '+' : ''}
            {r.points !== 0 ? r.points : ''} {r.text}
          </span>
        ))}
        {s.grade_reasons.length === 0 && (
          <span className="text-[11px] text-muted-foreground">
            {s.grade_pending
              ? 'grade pending: engine has not decided yet'
              : 'no grade factors fired (score 0)'}
          </span>
        )}
        {s.grade_frozen && (
          <span className="text-[11px] text-muted-foreground">
            Graded at {s.grade_emitted_at?.slice(11, 16) ?? '?'}, frozen
          </span>
        )}
      </div>
      {queued && !s.view_only && (s.warnings?.length ?? 0) > 0 && (
        <div className="mt-1 flex flex-wrap items-center gap-1">
          <span
            className="text-[11px] text-muted-foreground"
            title="Live context. These never change the grade."
          >
            Live now (grade unchanged):
          </span>
          {s.warnings?.map((w) => (
            <span
              key={w.code}
              className="rounded border border-amber-600 bg-amber-50 px-1.5 py-0.5 text-[11px] text-amber-800 dark:bg-amber-950 dark:text-amber-300"
            >
              {w.text}
            </span>
          ))}
        </div>
      )}
      {(s.view_only || s.paper?.status === 'taken') && (
        <div className="mt-1 text-xs">
          <span className={pnlClass(s.paper?.pnl)}>{paperLine(s)}</span>
          {s.shadow && s.shadow.close_r != null && (
            <span className="ml-2 text-muted-foreground">
              shadow: MFE {fmt(s.shadow.mfe_r)}R, MAE {fmt(s.shadow.mae_r)}R, close{' '}
              {fmt(s.shadow.close_r)}R
            </span>
          )}
        </div>
      )}
      {s.trade && (s.view_only || !s.position) && (
        <div className="mt-1 text-xs">
          <span className="font-medium">
            {s.trade.mode === 'LIVE' ? 'LIVE order' : 'DRY-RUN (not real)'}
          </span>{' '}
          fill {fmt(s.trade.fill_price)} x {s.trade.fill_qty ?? 0}
          {s.trade.exit_reason && (
            <>
              {' '}
              | exit {s.trade.exit_reason} @ {fmt(s.trade.exit_price)}
            </>
          )}
          {s.trade.realised_pnl != null && (
            <span className={pnlClass(s.trade.realised_pnl)}>
              {' '}
              | P&L {money(s.trade.realised_pnl)} ({signed(s.trade.realised_r)}R)
            </span>
          )}
        </div>
      )}
      {!s.view_only && s.position && <PositionBlock p={s.position} />}
      {open && (
        <div className="mt-2 grid gap-x-6 gap-y-1 rounded bg-muted/40 p-2 text-xs md:grid-cols-3">
          <div>
            Plan entry {fmt(s.plan.entry)}, LTP {fmt(s.ltp)}, limit {fmt(s.limit_price)}
          </div>
          <div>
            Capital {money(s.capital)} x {s.risk_pct ?? '-'}% = {money(s.risk_budget)} / SL dist{' '}
            {fmt(s.sl_distance)}
          </div>
          <div>
            Full size {s.qty_full || '-'}, by risk {s.qty_by_risk ?? '-'}
            {s.qty_limited_by && ` (limited by ${s.qty_limited_by})`}
          </div>
          <div>
            Margin {money(s.margin_required)}, position value {money(s.position_value)}
          </div>
          <div>Reward to TP1 {money(s.reward_rupees_tp1)}</div>
          <div>
            Opening {s.context?.opening ?? '-'}, day type {s.context?.day_type ?? '-'}
          </div>
          <div>
            Grade score {s.grade_score}, rules {s.grade_config_version ?? '-'}, snapshot{' '}
            {s.grade_snapshot_hash?.slice(0, 8) ?? '-'} | {s.grade_evidence}
            {s.grade_after_the_fact &&
              ' | computed after the fact from emit-time inputs, then frozen'}
          </div>
          <div className="md:col-span-2">Signal id {s.signal_id}</div>
          {s.block_reasons.length > 0 && (
            <div className="text-red-700 md:col-span-3">
              Blocks: {s.block_reasons.map((b) => b.message).join(' ')}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

const CHIP_STYLE: Record<ChipCode, string> = {
  OK: 'bg-green-600 text-white',
  CHANGED: 'bg-amber-500 text-white',
  NO_STOP: 'bg-red-600 text-white',
  CLOSED: 'bg-muted text-foreground',
  ENTRY_PENDING: 'bg-blue-600 text-white',
  STOP_TRIGGERED: 'bg-red-600 text-white',
  NO_FILL: 'bg-muted text-muted-foreground',
}

/** Minimal trade card: what the broker says now (read only). The page has no buttons for it. */
function PositionBlock({ p }: { p: LiveTailPosition }) {
  const total = p.realised + p.open_pnl
  return (
    <div className="mt-1 space-y-1 text-xs">
      {p.no_stop_banner && (
        <div className="rounded border-2 border-red-700 bg-red-600 p-2 font-bold text-white">
          {p.banner_text}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className={`rounded px-2 py-0.5 font-bold ${CHIP_STYLE[p.chip]}`}>
          {p.chip_label}
        </span>
        {p.changed_in_broker && (
          <span className="rounded border border-amber-600 px-1.5 py-0.5 font-medium text-amber-700">
            Changed in broker
          </span>
        )}
        <span>
          entry {p.entry_status ?? '?'} {p.filled}/{p.entry_qty}
          {p.avg_price != null && ` @ ${fmt(p.avg_price)}`}
        </span>
        <span>
          position {p.net_qty} (page recorded {p.recorded_qty})
        </span>
        <span>LTP {fmt(p.ltp)}</span>
        {p.exit_qty > 0 && (
          <span>
            exited {p.exit_qty} @ {fmt(p.avg_exit)}
          </span>
        )}
        <span>{p.exit_reason ?? '-'}</span>
        <span className={pnlClass(total)}>
          realised {money(p.realised)} | open {money(p.open_pnl)} | total {money(total)}
        </span>
        {p.unknown && <span className="font-semibold text-red-600">P&L not attributable</span>}
      </div>
      {p.detail && <div className="text-muted-foreground">{p.detail}</div>}
      {p.warning && <div className="font-medium text-red-600">{p.warning}</div>}
    </div>
  )
}

function Num({ label, v, bold, cls }: { label: string; v: string; bold?: boolean; cls?: string }) {
  return (
    <div className="min-w-[3.5rem] text-xs">
      <div className="text-muted-foreground">{label}</div>
      <div className={`${bold ? 'font-semibold text-sm' : 'font-medium'} ${cls ?? ''}`}>{v}</div>
    </div>
  )
}
