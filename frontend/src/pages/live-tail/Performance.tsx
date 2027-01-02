import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { liveTailApi, type PerfBucket, type PerfQuery, type PerfResult } from '@/api/liveTail'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { fmt, money, pnlClass, signed } from './format'

type Preset = 'selected' | 'today' | '7d' | '30d' | 'custom'

const PRESETS: { id: Preset; label: string }[] = [
  { id: 'selected', label: 'Selected day' },
  { id: 'today', label: 'Today' },
  { id: '7d', label: '7 days' },
  { id: '30d', label: '30 days' },
  { id: 'custom', label: 'Custom' },
]

function Metric({ label, value, cls }: { label: string; value: string; cls?: string }) {
  return (
    <div className="rounded border p-2">
      <div className="text-muted-foreground text-xs">{label}</div>
      <div className={`font-semibold ${cls ?? ''}`}>{value}</div>
    </div>
  )
}

function Breakdown({ title, rows }: { title: string; rows: PerfBucket[] }) {
  return (
    <div>
      <div className="mb-1 font-medium text-xs">{title}</div>
      <table className="w-full text-xs">
        <thead className="text-left text-muted-foreground">
          <tr>
            <th>key</th>
            <th>n</th>
            <th>win%</th>
            <th>P&L Rs</th>
            <th>R</th>
            <th>avg R</th>
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 && (
            <tr>
              <td colSpan={6} className="text-muted-foreground">
                none
              </td>
            </tr>
          )}
          {rows.map((r) => (
            <tr key={r.key} className="border-t">
              <td>{r.key}</td>
              <td>{r.trades}</td>
              <td>{fmt(r.win_rate, 0)}</td>
              <td className={pnlClass(r.pnl)}>{fmt(r.pnl, 0)}</td>
              <td className={pnlClass(r.r)}>{signed(r.r)}</td>
              <td>{signed(r.avg_r)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** Per-day P&L bars with the running equity line, drawn as plain SVG. */
function DayChart({ days }: { days: PerfResult['days'] }) {
  if (days.length === 0) return null
  const w = Math.max(320, days.length * 48)
  const h = 140
  const pad = 18
  const maxAbs = Math.max(
    1,
    ...days.map((d) => Math.abs(d.pnl)),
    ...days.map((d) => Math.abs(d.equity))
  )
  const mid = h / 2
  const bw = (w - pad * 2) / days.length
  const y = (v: number) => mid - (v / maxAbs) * (mid - pad)
  const line = days.map((d, i) => `${pad + i * bw + bw / 2},${y(d.equity)}`).join(' ')
  return (
    <div className="overflow-x-auto">
      <svg width={w} height={h} role="img" aria-label="Daily P&L bars and equity curve">
        <title>Daily P&L bars and equity curve</title>
        <line x1={pad} x2={w - pad} y1={mid} y2={mid} stroke="currentColor" strokeOpacity={0.3} />
        {days.map((d, i) => {
          const top = Math.min(y(d.pnl), mid)
          const bh = Math.max(1, Math.abs(y(d.pnl) - mid))
          return (
            <g key={d.day}>
              <rect
                x={pad + i * bw + bw * 0.2}
                y={top}
                width={bw * 0.6}
                height={bh}
                fill={d.pnl >= 0 ? '#16a34a' : '#dc2626'}
              >
                <title>{`${d.day}: ${d.pnl} Rs, ${d.r}R, ${d.trades} trades`}</title>
              </rect>
              <text
                x={pad + i * bw + bw / 2}
                y={h - 3}
                fontSize={9}
                textAnchor="middle"
                fill="currentColor"
              >
                {d.day.slice(5)}
              </text>
            </g>
          )
        })}
        <polyline points={line} fill="none" stroke="#2563eb" strokeWidth={2} />
      </svg>
      <div className="text-muted-foreground text-xs">
        Bars = day P&L, blue line = cumulative equity (Rs).
      </div>
    </div>
  )
}

export function PerformanceSection({ selectedDay }: { selectedDay: string }) {
  const [preset, setPreset] = useState<Preset>('selected')
  const [start, setStart] = useState(selectedDay)
  const [end, setEnd] = useState(selectedDay)
  const [includeDry, setIncludeDry] = useState(false)

  const q: PerfQuery =
    preset === 'selected'
      ? { preset: 'custom', start: selectedDay, end: selectedDay, includeDry }
      : preset === 'custom'
        ? { preset: 'custom', start, end, includeDry }
        : { preset, includeDry }

  const { data, error, isLoading } = useQuery({
    queryKey: ['live-tail-perf', q],
    queryFn: () => liveTailApi.performance(q),
    refetchInterval: 30000,
  })

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        {PRESETS.map((p) => (
          <Button
            key={p.id}
            size="sm"
            variant={preset === p.id ? 'default' : 'outline'}
            onClick={() => setPreset(p.id)}
          >
            {p.label}
          </Button>
        ))}
        {preset === 'custom' && (
          <>
            <Input
              type="date"
              className="h-8 w-40"
              value={start}
              onChange={(e) => setStart(e.target.value)}
              aria-label="Range start"
            />
            <Input
              type="date"
              className="h-8 w-40"
              value={end}
              onChange={(e) => setEnd(e.target.value)}
              aria-label="Range end"
            />
          </>
        )}
        <label className="flex items-center gap-1 text-xs">
          <input
            type="checkbox"
            checked={includeDry}
            onChange={(e) => setIncludeDry(e.target.checked)}
          />
          include dry-run trades (excluded by default)
        </label>
        <a
          className="ml-auto text-xs underline"
          href={liveTailApi.csvUrl(q)}
          download
          aria-label="Export trade log as CSV"
        >
          Export CSV
        </a>
      </div>
      {isLoading && <div className="text-sm">Loading...</div>}
      {error && <div className="text-red-600 text-sm">{String(error)}</div>}
      {data && <PerfBody d={data} />}
    </div>
  )
}

function PerfBody({ d }: { d: PerfResult }) {
  const c = d.counts
  return (
    <div className="space-y-3">
      <div className="text-muted-foreground text-xs">
        {d.from} to {d.to}. Real (LIVE) trades only{d.include_dry_run ? ' plus dry-run' : ''}; P&L
        is gross of charges.
        {c.open > 0 && ` ${c.open} open.`}
        {c.no_fill > 0 && ` ${c.no_fill} never filled.`}
        {c.unknown_pnl > 0 && ` ${c.unknown_pnl} closed with unknown P&L (not counted).`}
        {c.dry_run_excluded > 0 && ` ${c.dry_run_excluded} dry-run trades excluded.`}
      </div>
      {d.empty ? (
        <div className="rounded border border-dashed p-4 text-center text-muted-foreground text-sm">
          No closed live trades in this range yet.
        </div>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-2 text-sm md:grid-cols-4 lg:grid-cols-6">
            <Metric label="Trades" value={`${d.trades} (${d.wins}W / ${d.losses}L)`} />
            <Metric label="Win rate" value={d.win_rate == null ? '-' : `${fmt(d.win_rate, 1)}%`} />
            <Metric label="Total P&L" value={money(d.total_pnl)} cls={pnlClass(d.total_pnl)} />
            <Metric label="Total R" value={`${signed(d.total_r)}R`} cls={pnlClass(d.total_r)} />
            <Metric label="Average R" value={`${signed(d.avg_r)}R`} cls={pnlClass(d.avg_r)} />
            <Metric
              label="Profit factor"
              value={d.profit_factor == null ? 'n/a (no losses)' : fmt(d.profit_factor)}
            />
            <Metric
              label="Max drawdown"
              value={`${money(d.max_drawdown)} / ${fmt(d.max_drawdown_r)}R`}
            />
            <Metric
              label="Best trade"
              value={d.best ? `${d.best.symbol} ${money(d.best.pnl)} (${signed(d.best.r)}R)` : '-'}
            />
            <Metric
              label="Worst trade"
              value={
                d.worst ? `${d.worst.symbol} ${money(d.worst.pnl)} (${signed(d.worst.r)}R)` : '-'
              }
            />
            <Metric
              label="Avg slippage vs plan"
              value={`${signed(d.avg_slippage_r, 3)}R / Rs ${fmt(d.avg_slippage_rupees, 0)}`}
            />
          </div>
          <DayChart days={d.days} />
          <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
            <Breakdown title="By grade (frozen at emit)" rows={d.by_grade} />
            <Breakdown title="By TPO letter" rows={d.by_tpo} />
            <Breakdown title="By side" rows={d.by_side} />
            <Breakdown title="By entry hour (IST)" rows={d.by_hour} />
            <Breakdown title="By param version (hash)" rows={d.by_param_version} />
          </div>
        </>
      )}
      <div className="rounded border p-2 text-xs">
        <div className="font-medium">Live vs Paper (same signals)</div>
        <div className="text-muted-foreground">{d.paper_compare.label}</div>
        {d.paper_compare.matched === 0 ? (
          <div>No closed live trade has a closed paper outcome to compare yet.</div>
        ) : (
          <>
            <div>
              {d.paper_compare.matched} matched of {d.paper_compare.live_closed} closed. Live total{' '}
              {signed(d.paper_compare.live_total_r)}R vs PAPER{' '}
              {signed(d.paper_compare.paper_total_r)}R.
            </div>
            <div className="mt-1 max-h-32 overflow-y-auto">
              {d.paper_compare.pairs.map((p) => (
                <div key={`${p.day}-${p.symbol}`}>
                  {p.day} {p.symbol} {p.grade ?? ''}: live {signed(p.live_r)}R, PAPER{' '}
                  {signed(p.paper_r)}R
                </div>
              ))}
            </div>
          </>
        )}
      </div>
      <details>
        <summary className="cursor-pointer text-sm">Trade log ({d.trade_log.length})</summary>
        <div className="mt-1 max-h-96 overflow-auto">
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-background text-left text-muted-foreground">
              <tr>
                <th>Day</th>
                <th>Symbol</th>
                <th>Side</th>
                <th>TPO</th>
                <th>Gr</th>
                <th>Mode</th>
                <th>Entry</th>
                <th>Qty</th>
                <th>Exit</th>
                <th>Reason</th>
                <th>P&L</th>
                <th>R</th>
                <th>Slip R</th>
                <th>Status</th>
                <th>Params</th>
              </tr>
            </thead>
            <tbody>
              {d.trade_log.map((t) => (
                <tr key={t.id} className="border-t">
                  <td>{t.day}</td>
                  <td>{t.symbol}</td>
                  <td>{t.side}</td>
                  <td>{t.tpo ?? '-'}</td>
                  <td>{t.grade ?? '-'}</td>
                  <td>{t.mode === 'LIVE' ? 'LIVE' : 'DRY'}</td>
                  <td>{fmt(t.fill_price ?? t.limit_price)}</td>
                  <td>{t.fill_qty ?? t.qty ?? '-'}</td>
                  <td>{fmt(t.exit_price)}</td>
                  <td>{t.exit_reason ?? '-'}</td>
                  <td className={pnlClass(t.realised_pnl)}>{fmt(t.realised_pnl, 0)}</td>
                  <td>{signed(t.realised_r)}</td>
                  <td>{signed(t.slippage_r, 3)}</td>
                  <td>{t.status}</td>
                  <td className="font-mono">{t.param_hash ?? '-'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  )
}
