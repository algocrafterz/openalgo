import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { useState } from 'react'
import { type LiveTailSignal, liveTailApi } from '@/api/liveTail'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { fmt, money, newKey, pnlClass, shiftTradingDay } from './live-tail/format'
import { PerformanceSection } from './live-tail/Performance'
import { ModeBanner, SettingsPanel } from './live-tail/SettingsPanel'
import { SignalCard } from './live-tail/SignalCard'
import { StrategyParams } from './live-tail/StrategyParams'

const GRADE_ORDER: Record<string, number> = { A: 0, B: 1, C: 2 }

function sortSignals(rows: LiveTailSignal[]): LiveTailSignal[] {
  return [...rows].sort((a, b) => {
    const qa = a.decision === 'queued' ? 0 : 1
    const qb = b.decision === 'queued' ? 0 : 1
    if (qa !== qb) return qa - qb
    if (qa === 0) {
      const g = (GRADE_ORDER[a.grade ?? ''] ?? 3) - (GRADE_ORDER[b.grade ?? ''] ?? 3)
      if (g !== 0) return g
      if (a.grade_score !== b.grade_score) return b.grade_score - a.grade_score
    }
    return (b.seen_at ?? '').localeCompare(a.seen_at ?? '')
  })
}

export default function LiveTail() {
  const qc = useQueryClient()
  const [day, setDay] = useState<string | null>(null) // null = today
  const [pending, setPending] = useState<{
    sig: LiveTailSignal
    key: string
    override: boolean
  } | null>(null)
  const [overrides, setOverrides] = useState<Record<string, boolean>>({})
  const [message, setMessage] = useState<string | null>(null)
  const [showSkipped, setShowSkipped] = useState(false)

  const { data, error, isLoading } = useQuery({
    queryKey: ['live-tail', day],
    queryFn: () => liveTailApi.get(day ?? undefined),
    refetchInterval: day ? false : 4000,
  })
  const settings = useQuery({ queryKey: ['live-tail-settings'], queryFn: liveTailApi.settings })

  const place = useMutation({
    mutationFn: (p: { sig: LiveTailSignal; key: string; override: boolean }) =>
      liveTailApi.place(
        p.sig.signal_id,
        p.key,
        p.override ? (p.sig.qty_if_override ?? 0) : p.sig.qty,
        p.override
      ),
    onSuccess: (r) => setMessage(r.message),
    onError: (e: Error) => setMessage(e.message),
    onSettled: () => {
      setPending(null)
      qc.invalidateQueries({ queryKey: ['live-tail'] })
      qc.invalidateQueries({ queryKey: ['live-tail-perf'] })
    },
  })

  if (isLoading) return <div className="p-6">Loading...</div>
  if (error || !data) return <div className="p-6 text-red-600">{String(error)}</div>
  const { state } = data
  const st = state.day
  const viewDay = data.day
  const isToday = !data.view_only
  const live = state.mode === 'LIVE'
  const sorted = sortSignals(data.signals)
  const queued = sorted.filter((s) => s.decision === 'queued')
  const skipped = sorted.filter((s) => s.decision !== 'queued')
  const counts = { A: 0, B: 0, C: 0 }
  for (const s of queued) if (s.grade) counts[s.grade] += 1

  const goTo = (d: string) => setDay(d >= data.today ? null : d)

  return (
    <div className="space-y-3 p-4">
      <ModeBanner settings={settings.data} />

      {isToday && st.breached && (
        <div className="rounded-md border-2 border-red-700 bg-red-100 p-3 font-bold text-red-800">
          DAY LOSS LIMIT REACHED: loss Rs {fmt(st.loss, 0)} of limit Rs {fmt(st.limit, 0)}. New
          entries are blocked.
        </div>
      )}
      {isToday && st.unknown && (
        <div className="rounded border border-red-500 bg-red-50 p-2 text-red-700 text-sm">
          Day P&L could not be read from Flattrade: new entries are blocked.
        </div>
      )}

      <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-md border bg-muted/30 px-3 py-2 text-sm">
        <span>
          Capital <b>{money(state.capital)}</b>
          {state.risk_per_trade != null && (
            <span className="text-muted-foreground text-xs">
              {' '}
              (1R = {money(state.risk_per_trade)} at {state.risk_pct}%)
            </span>
          )}
        </span>
        <span>
          Day P&L <b className={pnlClass(st.total)}>{money(st.total)}</b>
          {st.limit != null && (
            <span className="text-muted-foreground text-xs">
              {' '}
              vs limit -{money(st.limit).replace('Rs ', '')} (left {money(st.remaining)})
            </span>
          )}
        </span>
        <span>
          Orders{' '}
          <b>
            {st.orders_today}/{st.max_orders}
          </b>
        </span>
        <span>
          Mode <b>{live ? 'LIVE' : 'DRY-RUN'}</b>
        </span>
        <span className="text-muted-foreground text-xs">
          Setups A {counts.A} / B {counts.B} / C {counts.C}
        </span>
        {isToday && !state.market_open && (
          <span className="text-amber-700 text-xs">market closed</span>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Button
          size="icon"
          variant="outline"
          aria-label="Previous trading day"
          onClick={() => goTo(shiftTradingDay(viewDay, -1))}
        >
          <ChevronLeft className="size-4" />
        </Button>
        <Input
          type="date"
          className="h-9 w-44"
          value={viewDay}
          max={data.today}
          aria-label="Signals date"
          onChange={(e) => e.target.value && goTo(e.target.value)}
        />
        <Button
          size="icon"
          variant="outline"
          aria-label="Next trading day"
          disabled={isToday}
          onClick={() => goTo(shiftTradingDay(viewDay, 1))}
        >
          <ChevronRight className="size-4" />
        </Button>
        {!isToday && (
          <Button size="sm" variant="outline" onClick={() => setDay(null)}>
            Today
          </Button>
        )}
        {!isToday && (
          <span className="rounded bg-muted px-2 py-1 font-medium text-xs">
            VIEW ONLY: {viewDay}. Nothing on this date can place orders. PAPER results are the
            engine's simulation.
          </span>
        )}
      </div>

      <StrategyParams params={data.params} />

      {message && <div className="rounded border p-2 text-sm">{message}</div>}
      {data.notes.length > 0 && (
        <div className="text-amber-700 text-xs">{data.notes.join('; ')}</div>
      )}

      <div className="space-y-2">
        {queued.length === 0 && (
          <div className="rounded border border-dashed p-4 text-center text-muted-foreground text-sm">
            No queued tail signals on {viewDay}.
          </div>
        )}
        {queued.map((s) => (
          <SignalCard
            key={s.signal_id}
            s={s}
            data={data}
            busy={place.isPending}
            override={!!overrides[s.signal_id]}
            onOverride={(v) => setOverrides((o) => ({ ...o, [s.signal_id]: v }))}
            onPlace={(sig) =>
              setPending({
                sig,
                key: newKey(),
                override: !!overrides[sig.signal_id] && sig.grade === 'C',
              })
            }
          />
        ))}
      </div>

      {skipped.length > 0 && (
        <div>
          <Button size="sm" variant="ghost" onClick={() => setShowSkipped((v) => !v)}>
            {showSkipped ? 'Hide' : 'Show'} skipped by the engine ({skipped.length})
          </Button>
          {showSkipped && (
            <div className="mt-1 space-y-1">
              {skipped.map((s) => (
                <SignalCard
                  key={s.signal_id}
                  s={s}
                  data={data}
                  busy
                  override={false}
                  onOverride={() => undefined}
                  onPlace={() => undefined}
                />
              ))}
            </div>
          )}
        </div>
      )}

      <details open className="rounded-md border p-3">
        <summary className="cursor-pointer font-semibold">Performance</summary>
        <div className="mt-2">
          <PerformanceSection selectedDay={viewDay} />
        </div>
      </details>

      <details className="rounded-md border p-3">
        <summary className="cursor-pointer font-semibold">Risk settings and grade rules</summary>
        <div className="mt-2">
          <SettingsPanel settings={settings.data} />
        </div>
      </details>

      <details className="rounded-md border p-3">
        <summary className="cursor-pointer font-semibold">Order audit log ({viewDay})</summary>
        <div className="mt-1 space-y-1 text-xs">
          {data.orders.length === 0 && <div>No orders recorded.</div>}
          {data.orders.map((o) => (
            <div key={o.id}>
              {o.created_at} {o.mode} {o.kind} {o.side} {o.qty} {o.symbol} @ {fmt(o.price)}{' '}
              {o.status} {o.order_id ?? ''} {o.refusal_reason ?? ''}
            </div>
          ))}
        </div>
      </details>

      <Dialog
        open={pending !== null}
        onOpenChange={(o) => !o && !place.isPending && setPending(null)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {pending?.sig.action} {pending?.sig.symbol} ({live ? 'LIVE' : 'DRY-RUN'}) grade{' '}
              {pending?.sig.grade} (frozen)
              {pending?.override && ' OVERRIDE'}
            </DialogTitle>
            <DialogDescription>
              {pending &&
                `Full size ${pending.sig.qty_full} x grade multiplier ${
                  pending.override ? pending.sig.size_mult_if_override : pending.sig.size_mult
                } = qty ${pending.override ? pending.sig.qty_if_override : pending.sig.qty}. Capital Rs ${fmt(
                  pending.sig.capital,
                  0
                )}, risk ${pending.sig.risk_pct}% = Rs ${fmt(pending.sig.risk_budget, 0)} at full size, SL distance ${fmt(
                  pending.sig.sl_distance
                )}, limit ${fmt(pending.sig.limit_price)}, stop trigger ${fmt(pending.sig.plan.sl)}. ${
                  live ? 'This sends a REAL order. ' : 'Dry-run: nothing is sent. '
                }The server sizes from the grade frozen when the tail formed. Right after the entry an SL order is placed for the quantity filled within a few seconds. The page places nothing else: cancel, exit and any later stop are done in the Flattrade app. The server recomputes the size (not the grade) before sending.`}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setPending(null)} disabled={place.isPending}>
              Cancel
            </Button>
            <Button onClick={() => pending && place.mutate(pending)} disabled={place.isPending}>
              {place.isPending ? 'Sending...' : 'Confirm'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
