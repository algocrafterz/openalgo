import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Download, Gauge, Loader2, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import { discretionaryPnlApi } from '@/api/discretionaryPnl'
import {
  type BrokerCharges,
  type DateRange,
  type NetDailyPnlPoint,
  type PerformancePeriod,
  type SymbolPnl,
  strategyPnlApi,
} from '@/api/strategyPnl'
import { DataHealthBanner } from '@/components/DataHealthBanner'
import { DataQualityBanner } from '@/components/DataQualityBanner'
import { DiscretionaryPerformance } from '@/components/discretionary-pnl/DiscretionaryPerformance'
import { SourceSelector } from '@/components/discretionary-pnl/SourceSelector'
import { StrategyModeBadge } from '@/components/StrategyModeBadge'
import { ChargeBasesCard } from '@/components/strategy-pnl/ChargeBasesCard'
import { CloseBreakdowns } from '@/components/strategy-pnl/CloseBreakdowns'
import { EdgeCheckCard } from '@/components/strategy-pnl/EdgeCheckCard'
import {
  EquityDrawdownChart,
  GROSS_LINE_COLOR,
} from '@/components/strategy-pnl/EquityDrawdownChart'
import { HoldBuckets } from '@/components/strategy-pnl/HoldBuckets'
import { HoldStatsRow } from '@/components/strategy-pnl/HoldStats'
import { ExcursionCard, InsightsPanel } from '@/components/strategy-pnl/InsightsPanel'
import { MarketStateCard } from '@/components/strategy-pnl/MarketStateCard'
import { MetricCard } from '@/components/strategy-pnl/MetricCard'
import { ModeComparisonCard } from '@/components/strategy-pnl/ModeComparisonCard'
import {
  ChargesImpactSection,
  ProfitabilitySection,
  QualitySection,
  RiskSection,
} from '@/components/strategy-pnl/PerformanceSummary'
import { PortfolioComparison } from '@/components/strategy-pnl/PortfolioComparison'
import { SessionSummary } from '@/components/strategy-pnl/SessionSummary'
import { SessionTrades } from '@/components/strategy-pnl/SessionTrades'
import { StrategyComparisonTable } from '@/components/strategy-pnl/StrategyComparisonTable'
import { StrategyFilterPicker } from '@/components/strategy-pnl/StrategyFilterPicker'
import { StrategyReports } from '@/components/strategy-pnl/StrategyReports'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { EmptyState } from '@/components/ui/empty-state'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useOrderEventRefresh } from '@/hooks/useOrderEventRefresh'
import {
  DISCRETIONARY_SOURCE,
  resolveSource,
  type SourceAvailability,
} from '@/lib/discretionaryPnlView'
import { isEffectiveDark } from '@/lib/effectiveTheme'
import {
  onlyStrategy,
  parseStrategyFilter,
  type StrategyFilter,
  writeStrategyFilter,
} from '@/lib/strategyFilter'
import {
  type ChargesBasisFields,
  chargesLabel,
  estimateNoteText,
  preliminaryText,
  fmtDate,
  knownChargesWord,
  pnlClass,
  rExcludedText,
  slippageHint,
  todayIst,
} from '@/lib/strategyPnlView'
import { cn, makeFormatCurrency } from '@/lib/utils'
import { useAuthStore } from '@/stores/authStore'
import { onModeChange, useThemeStore } from '@/stores/themeStore'
import { showToast } from '@/utils/toast'

const PERIODS: { value: PerformancePeriod; label: string }[] = [
  { value: '1d', label: '1D' },
  { value: '7d', label: '7D' },
  { value: '15d', label: '15D' },
  { value: '30d', label: '30D' },
  { value: '90d', label: '90D' },
  { value: 'ytd', label: 'YTD' },
  { value: 'all', label: 'All' },
  { value: 'custom', label: 'Custom' },
]

const PERIOD_VALUES = new Set<string>(PERIODS.map((p) => p.value))
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/

/** "30 Oct 2026" or "05 Oct 2026 - 20 Oct 2026" for the range the server resolved. */
function rangeLabel(start: string | undefined, end: string | undefined): string {
  if (!start || !end) return ''
  return start === end ? fmtDate(start) : `${fmtDate(start)} - ${fmtDate(end)}`
}

function validRange(range: DateRange): boolean {
  return ISO_DATE.test(range.start) && ISO_DATE.test(range.end) && range.start <= range.end
}

const POLL_MS = 60_000

/** Colour for a charges-to-profit share: half the profit is a warning, all of it a loss. */
function chargesDragClass(pct: number | null | undefined): string {
  if (pct == null) return 'text-muted-foreground'
  if (pct >= 100) return 'text-red-600'
  if (pct >= 50) return 'text-amber-600'
  return ''
}

function fmtRatio(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return value.toFixed(2)
}

function SymbolTable({
  title,
  rows,
  formatCurrency,
}: {
  title: string
  rows: SymbolPnl[]
  formatCurrency: (value: number) => string
}) {
  return (
    <div>
      <div className="text-sm font-medium mb-2">{title}</div>
      {rows.length === 0 ? (
        <div className="text-sm text-muted-foreground">None in this period</div>
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Symbol</TableHead>
              <TableHead className="text-right">Trades</TableHead>
              <TableHead className="text-right">Win Rate</TableHead>
              <TableHead className="text-right">Gross P&amp;L</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.symbol}>
                <TableCell className="font-medium">{r.symbol}</TableCell>
                <TableCell className="text-right font-mono">{r.trades}</TableCell>
                <TableCell className="text-right font-mono">{r.win_rate.toFixed(0)}%</TableCell>
                <TableCell className={cn('text-right font-mono', pnlClass(r.net_pnl))}>
                  {formatCurrency(r.net_pnl)}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </div>
  )
}

function BrokerChargesCard({
  rows,
  assumed,
  basis,
  formatCurrency,
}: {
  rows: BrokerCharges[]
  assumed: boolean
  basis: ChargesBasisFields
  formatCurrency: (value: number) => string
}) {
  if (rows.length === 0) return null
  return (
    <Card>
      <CardHeader>
        <CardTitle>Charges by broker</CardTitle>
      </CardHeader>
      <CardContent className="py-0">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Broker</TableHead>
              <TableHead className="text-right">Trades</TableHead>
              <TableHead className="text-right">Gross P&amp;L</TableHead>
              <TableHead className="text-right">{chargesLabel(basis)}</TableHead>
              <TableHead className="text-right">Charges % of profit</TableHead>
              <TableHead className="text-right">Net P&amp;L</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((r) => (
              <TableRow key={r.broker}>
                <TableCell className="font-medium">
                  {r.label}
                  {r.assumed && (
                    <span className="ml-2 text-xs text-amber-600" title="Assumed fee schedule">
                      assumed rates
                    </span>
                  )}
                </TableCell>
                <TableCell className="text-right font-mono">{r.trades}</TableCell>
                <TableCell className={cn('text-right font-mono', pnlClass(r.gross))}>
                  {formatCurrency(r.gross)}
                </TableCell>
                <TableCell className="text-right font-mono text-muted-foreground">
                  {r.est_costs == null ? '—' : formatCurrency(r.est_costs)}
                </TableCell>
                <TableCell
                  className={cn('text-right font-mono', chargesDragClass(r.charges_pct_of_gross))}
                >
                  {r.charges_pct_of_gross == null ? '—' : `${r.charges_pct_of_gross.toFixed(1)}%`}
                </TableCell>
                <TableCell className={cn('text-right font-mono', pnlClass(r.net_after_costs ?? 0))}>
                  {r.net_after_costs == null ? '—' : formatCurrency(r.net_after_costs)}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {rows
          .filter((r) => r.attention)
          .map((r) => (
            <p key={`attn-${r.broker}`} className="text-xs text-amber-600 py-1">
              {r.label}: {r.attention}
            </p>
          ))}
        <p className="text-xs text-muted-foreground py-2">
          Each broker's trades are priced on that broker's own brokerage; taxes and exchange fees
          are the same everywhere.
          {assumed && ' Rows marked "assumed rates" use a typical discount-broker schedule.'}
        </p>
      </CardContent>
    </Card>
  )
}

function CalendarHeatmap({
  dailyPnl,
  formatCurrency,
  onSelectDay,
}: {
  dailyPnl: NetDailyPnlPoint[]
  formatCurrency: (v: number) => string
  onSelectDay: (day: string) => void
}) {
  const { grid, maxAbs } = useMemo(() => {
    if (dailyPnl.length === 0) return { grid: [] as (NetDailyPnlPoint | null)[][], maxAbs: 1 }
    const maxAbsPnl = Math.max(1, ...dailyPnl.map((d) => Math.abs(d.pnl ?? 0)))
    const firstDate = new Date(`${dailyPnl[0].date}T00:00:00`)
    // Monday-first week, so the grid reads left-to-right by calendar week.
    const startOffset = (firstDate.getDay() + 6) % 7
    const cells: (NetDailyPnlPoint | null)[] = Array(startOffset).fill(null)
    cells.push(...dailyPnl)
    while (cells.length % 7 !== 0) cells.push(null)
    const weeks: (NetDailyPnlPoint | null)[][] = []
    for (let w = 0; w < cells.length / 7; w++) {
      weeks.push(cells.slice(w * 7, w * 7 + 7))
    }
    return { grid: weeks, maxAbs: maxAbsPnl }
  }, [dailyPnl])

  if (grid.length === 0) {
    return <p className="text-sm text-muted-foreground py-3">No daily history in this range yet.</p>
  }

  return (
    <div className="flex gap-1 overflow-x-auto pb-2">
      {grid.map((week, wi) => (
        <div key={`week-${wi}`} className="flex flex-col gap-1">
          {week.map((day, di) => {
            if (!day) {
              return <div key={`empty-${wi}-${di}`} className="h-3.5 w-3.5" />
            }
            if (day.pnl == null) {
              // A charge on this day is unknown: no net result, shown hatched, never as 0.
              const text = `${day.date}: net not available, a charge is unknown`
              return (
                <button
                  type="button"
                  key={day.date}
                  title={text}
                  aria-label={`Open ${day.date}, net not available`}
                  className="h-3.5 w-3.5 rounded-sm p-0 border border-dashed border-muted-foreground/50 cursor-pointer focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
                  onClick={() => onSelectDay(day.date)}
                />
              )
            }
            const pnl = day.pnl
            const intensity = Math.min(1, Math.abs(pnl) / maxAbs)
            const bg =
              pnl > 0
                ? `rgba(34, 197, 94, ${0.15 + intensity * 0.65})`
                : pnl < 0
                  ? `rgba(239, 68, 68, ${0.15 + intensity * 0.65})`
                  : 'rgba(148, 163, 184, 0.2)'
            return (
              <button
                type="button"
                key={day.date}
                title={`${day.date}: ${formatCurrency(pnl)}`}
                aria-label={`Open ${day.date}, P&L ${formatCurrency(pnl)}`}
                className="h-3.5 w-3.5 rounded-sm p-0 border-0 cursor-pointer focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
                style={{ backgroundColor: bg }}
                onClick={() => onSelectDay(day.date)}
              />
            )
          })}
        </div>
      ))}
    </div>
  )
}

function EquityLegend({
  coverage,
  basis,
}: {
  coverage: { covered: number; total: number } | undefined
  basis: ChargesBasisFields
}) {
  const partial = !!coverage && coverage.covered < coverage.total
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-2 text-xs text-muted-foreground">
      <span className="flex items-center gap-1">
        <span className="inline-block h-0.5 w-4 bg-green-500" />
        Equity after charges
      </span>
      <span className="flex items-center gap-1">
        <span
          className="inline-block w-4 border-t-2 border-dashed"
          style={{ borderColor: GROSS_LINE_COLOR }}
        />
        Before charges
      </span>
      {partial && (
        <span>
          {chargesLabel(basis)} known for {coverage.covered} of {coverage.total} trades; the rest
          are left out of the after-charges curve
        </span>
      )}
    </div>
  )
}

export default function StrategyDailyPerformance() {
  const { user } = useAuthStore()
  const formatCurrency = useMemo(() => makeFormatCurrency(user?.broker), [user?.broker])
  const { mode: themeMode, appMode: themeAppMode } = useThemeStore()
  const isDarkMode = isEffectiveDark(themeMode, themeAppMode)
  const queryClient = useQueryClient()

  // Period, range and strategy live in the URL, so a refresh or a shared link
  // reopens the same view.
  const [searchParams, setSearchParams] = useSearchParams()
  // The source (strategies or discretionary) is local to this page and in the URL. Discretionary
  // applies only when the server says it is enabled; if that is unknown the page waits, and if the
  // endpoint is missing, off or failing it falls back to strategies. Status is fetched once.
  const statusQuery = useQuery({
    queryKey: ['discretionary-status'],
    queryFn: discretionaryPnlApi.status,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  })
  const availability: SourceAvailability = statusQuery.isPending
    ? 'pending'
    : statusQuery.data
      ? 'enabled'
      : 'disabled'
  const source = resolveSource(searchParams.get('source'), availability)
  const isStrategies = source === 'strategies'
  const isDisc = source === 'discretionary'
  const rawPeriod = searchParams.get('period') ?? '7d'
  const period = (PERIOD_VALUES.has(rawPeriod) ? rawPeriod : '7d') as PerformancePeriod
  const filter = useMemo(() => parseStrategyFilter(searchParams), [searchParams])
  const appliedRange = useMemo<DateRange>(
    () => ({ start: searchParams.get('start') ?? '', end: searchParams.get('end') ?? '' }),
    [searchParams]
  )
  const [draftRange, setDraftRange] = useState<DateRange>(appliedRange)
  // Back/forward navigation changes the URL range; keep the pickers in step.
  useEffect(() => setDraftRange(appliedRange), [appliedRange])
  const isCustom = period === 'custom'
  const rangeReady = !isCustom || validRange(appliedRange)
  const range = isCustom ? appliedRange : undefined

  const updateParams = useCallback(
    (changes: Record<string, string | null>) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev)
          for (const [key, value] of Object.entries(changes)) {
            if (value === null) next.delete(key)
            else next.set(key, value)
          }
          return next
        },
        { replace: true }
      )
    },
    [setSearchParams]
  )

  const setSource = (next: 'strategies' | 'discretionary') =>
    updateParams({ source: next === 'discretionary' ? 'discretionary' : null })

  // The server says Discretionary is off (or unreachable): the page already shows strategies, so
  // drop the stale ?source=discretionary from the URL. Replace, never a history entry.
  useEffect(() => {
    if (availability === 'disabled' && searchParams.get('source') === DISCRETIONARY_SOURCE) {
      updateParams({ source: null })
    }
  }, [availability, searchParams, updateParams])

  const setPeriod = (value: PerformancePeriod) => {
    if (value !== 'custom') {
      updateParams({ period: value, start: null, end: null })
      return
    }
    // Seed the picker with the last 7 days so Custom shows data at once.
    const end = todayIst()
    const start = new Date(`${end}T00:00:00`)
    start.setDate(start.getDate() - 6)
    const seeded = appliedRange.start
      ? appliedRange
      : { start: new Intl.DateTimeFormat('en-CA').format(start), end }
    setDraftRange(seeded)
    updateParams({ period: value, start: seeded.start, end: seeded.end })
  }

  const openDay = (day: string) => {
    setDraftRange({ start: day, end: day })
    updateParams({ period: 'custom', start: day, end: day })
  }

  const [exporting, setExporting] = useState(false)
  const exportCsv = async () => {
    setExporting(true)
    try {
      const { blob, filename } = await strategyPnlApi.exportTrades(filter, period, range)
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      link.click()
      link.remove()
      URL.revokeObjectURL(url)
    } catch (error) {
      showToast.error(error instanceof Error ? error.message : 'Could not export the trades.')
    } finally {
      setExporting(false)
    }
  }

  const setFilter = useCallback(
    (next: StrategyFilter) => {
      setSearchParams((prev) => writeStrategyFilter(prev, next), { replace: true })
    },
    [setSearchParams]
  )

  // Every strategy seen on this page in the current mode, kept while the filter
  // hides some of them, so an excluded one can be added back.
  const [knownNames, setKnownNames] = useState<string[]>([])
  const knownMode = useRef<string | undefined>(undefined)
  const nothingSelected = filter.none === true
  const queriesEnabled = rangeReady && !nothingSelected

  // The mode comes from the app, which is settled before this page renders.
  const appMode = useThemeStore((state) => state.appMode)
  const clientMode: 'live' | 'analyze' = appMode === 'analyzer' ? 'analyze' : 'live'

  const applyDraftRange = () => {
    if (validRange(draftRange)) updateParams({ start: draftRange.start, end: draftRange.end })
  }

  // Closed trades are only pushed on fill events, so a missed event (socket
  // down, app restarted) would leave the page stale until reload. A slow poll
  // also picks up fills the server-side reconcile recovers from the broker.
  // TanStack Query pauses this while the tab is hidden.
  const compareQuery = useQuery({
    queryKey: ['strategy-daily-compare', filter, period, range?.start, range?.end],
    // With nothing selected this is one unfiltered request that only fills the
    // picker's strategy list; its rows are never shown.
    queryFn: () => strategyPnlApi.compare(period, range, nothingSelected ? undefined : filter),
    enabled: rangeReady && isStrategies,
    refetchInterval: nothingSelected ? false : POLL_MS,
  })

  const dailyQuery = useQuery({
    queryKey: ['strategy-daily', clientMode, filter, period, range?.start, range?.end],
    queryFn: () => strategyPnlApi.daily(filter, period, range),
    enabled: queriesEnabled && isStrategies,
    refetchInterval: POLL_MS,
  })

  const refresh = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ['strategy-daily-compare'] })
    queryClient.invalidateQueries({ queryKey: ['strategy-daily'] })
  }, [queryClient])
  // A mode switch changes the daily query key, which fetches the new mode's report.
  // Refreshing it here would send the old key out again.
  const refreshCompare = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ['strategy-daily-compare'] })
  }, [queryClient])

  useOrderEventRefresh(refresh, { events: ['order_event', 'analyzer_update'] })

  useEffect(() => {
    const unsubscribe = onModeChange(() => refreshCompare())
    return () => unsubscribe()
  }, [refreshCompare])

  const strategies = compareQuery.data?.strategies ?? []
  const listedNames = compareQuery.data?.all_strategies
  const listedMode = compareQuery.data?.mode
  useEffect(() => {
    if (!listedNames) return
    const modeChanged = knownMode.current !== undefined && knownMode.current !== listedMode
    knownMode.current = listedMode
    setKnownNames((prev) => {
      const base = modeChanged ? [] : prev
      const merged = [...new Set([...base, ...listedNames])].sort()
      return merged.length === prev.length && !modeChanged ? prev : merged
    })
  }, [listedNames, listedMode])
  const strategyNames = useMemo(
    () => [...new Set([...knownNames, ...filter.include, ...filter.exclude])].sort(),
    [knownNames, filter]
  )
  const daily = dailyQuery.data
  const dailyMode = daily?.mode
  // The response mode is only a hint. If it differs from the app's mode (another
  // device may have switched), ask the server for its mode, as AuthSync does. A
  // stale response cannot change the app mode: only the server's answer can, and
  // when it agrees with the app nothing changes. One ask per mismatched response
  // mode; the guard is released once the response matches the app's mode again,
  // so a later switch on another device is reconciled too.
  const reconciledMode = useRef<string | undefined>(undefined)
  useEffect(() => {
    if (!dailyMode) return
    if (dailyMode === clientMode) {
      reconciledMode.current = undefined
      return
    }
    if (reconciledMode.current === dailyMode) return
    reconciledMode.current = dailyMode
    void useThemeStore.getState().syncAppMode()
  }, [dailyMode, clientMode])
  const includedChips = daily?.included ?? []
  const excludedChips = daily?.excluded ?? filter.exclude
  const dailyError = daily?.status === 'error' ? daily.message : null
  const isFetching = compareQuery.isFetching || dailyQuery.isFetching
  // One resolved day (1D, or a one-day custom range) shows the trade list
  // instead of ratios that mean nothing over a single session.
  const isToday = !!daily?.start_date && daily.start_date === daily.end_date
  const shownRange = rangeLabel(daily?.start_date, daily?.end_date)
  const isLastSession = period === '1d' && !!daily?.end_date && daily.end_date !== todayIst()
  const draftValid = validRange(draftRange)
  const bySymbol = daily?.by_symbol ?? []

  return (
    <div
      className={
        isDisc
          ? 'space-y-6 2xl:relative 2xl:left-1/2 2xl:w-[max(100%,min(1600px,calc(100vw_-_3rem)))] 2xl:-translate-x-1/2'
          : 'space-y-6'
      }
    >
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <div className="flex items-center gap-3">
            <h1 className="text-3xl font-bold tracking-tight">
              {isDisc ? 'Discretionary Performance' : 'Strategy Daily Performance'}
            </h1>
            {isStrategies && <StrategyModeBadge mode={daily?.mode} />}
          </div>
          <p className="text-muted-foreground">
            {isDisc
              ? 'Trades you placed yourself at the broker, rebuilt from the fill ledger: realized P&L before and after estimated charges, open positions and unrealized P&L when you fetch prices.'
              : "Day-by-day strategy performance after charges - net profit, expectancy, drawdown, trade quality, consistency and charges impact, with one verdict per strategy and the sample behind it. 1D shows the last traded session's trades instead of ratios. Sandbox and Live are tracked separately."}
          </p>
          {isStrategies && shownRange && (
            <p className="text-sm mt-1">
              Showing <span className="font-medium">{shownRange}</span>
              {isLastSession && (
                <span className="text-muted-foreground"> (last traded session)</span>
              )}
            </p>
          )}
          {isStrategies &&
            !nothingSelected &&
            (includedChips.length > 0 || excludedChips.length > 0) && (
              <div className="flex flex-wrap items-center gap-1.5 mt-2">
                {includedChips.map((name) => (
                  <span key={`in-${name}`} className="rounded-full border px-2 py-0.5 text-xs">
                    {name}
                  </span>
                ))}
                {excludedChips.map((name) => (
                  <span
                    key={`out-${name}`}
                    className="rounded-full border border-red-600/40 px-2 py-0.5 text-xs text-red-600"
                  >
                    Excluded: {name}
                  </span>
                ))}
              </div>
            )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <SourceSelector
            enabled={availability === 'enabled'}
            value={isDisc ? 'discretionary' : 'strategies'}
            onChange={setSource}
          />
          {isStrategies && (
            <StrategyFilterPicker filter={filter} names={strategyNames} onChange={setFilter} />
          )}
          <Select value={period} onValueChange={(v) => setPeriod(v as PerformancePeriod)}>
            <SelectTrigger className="w-[120px] shrink-0">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PERIODS.map((p) => (
                <SelectItem key={p.value} value={p.value}>
                  {p.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {isCustom && (
            <form
              className="flex flex-wrap items-center gap-2"
              onSubmit={(e) => {
                e.preventDefault()
                applyDraftRange()
              }}
            >
              <Input
                type="date"
                aria-label="Start date"
                className="w-[150px]"
                value={draftRange.start}
                max={draftRange.end || todayIst()}
                onChange={(e) => setDraftRange((r) => ({ ...r, start: e.target.value }))}
                aria-invalid={!draftValid}
              />
              <span className="text-muted-foreground text-sm">to</span>
              <Input
                type="date"
                aria-label="End date"
                className="w-[150px]"
                value={draftRange.end}
                min={draftRange.start || undefined}
                max={todayIst()}
                onChange={(e) => setDraftRange((r) => ({ ...r, end: e.target.value }))}
                aria-invalid={!draftValid}
              />
              <Button
                type="submit"
                size="sm"
                disabled={
                  !draftValid ||
                  (draftRange.start === appliedRange.start && draftRange.end === appliedRange.end)
                }
              >
                Apply
              </Button>
            </form>
          )}
          <Button variant="outline" size="sm" onClick={refresh} disabled={isFetching}>
            <RefreshCw className={cn('h-4 w-4 mr-2', isFetching && 'animate-spin')} />
            Refresh
          </Button>
          {isStrategies && (
            <Button
              variant="outline"
              size="sm"
              onClick={exportCsv}
              disabled={!queriesEnabled || exporting}
            >
              <Download className={cn('h-4 w-4 mr-2', exporting && 'animate-pulse')} />
              Export CSV
            </Button>
          )}
        </div>
      </div>

      {isStrategies && (
        <DataHealthBanner health={daily?.data_health ?? compareQuery.data?.data_health} />
      )}
      {isStrategies && <DataQualityBanner quality={daily?.data_quality} />}

      {isStrategies && (
        <div className="flex items-start gap-2 rounded-lg border border-muted-foreground/20 bg-muted/40 p-3 text-sm text-muted-foreground">
          <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
          <span>
            History starts from the day this page was deployed - trades closed before that are not
            reconstructed. A net total or net per trade is shown only when every charge in the range
            is known; otherwise it shows a dash, never a zero, with the gross labelled beside it.
            Figures that state their sample use the trades whose charge is known. Sandbox charges
            are the ones the Sandbox recorded; other charges use the India intraday schedule (the
            placing broker's own brokerage, plus STT, exchange fees, stamp duty, GST), count each
            entry order once however many exit legs follow, and exclude slippage. Drawdown is in
            rupees: no capital allocation is stored, so no percentage of capital is shown. R is
            shown only for trades whose signal stop could be identified.
          </span>
        </div>
      )}

      {source === 'pending' ? (
        <div className="flex items-center justify-center py-12">
          <Loader2 className="h-8 w-8 animate-spin" />
        </div>
      ) : isDisc ? (
        <DiscretionaryPerformance
          period={period}
          range={range}
          rangeReady={rangeReady}
          formatCurrency={formatCurrency}
          isDarkMode={isDarkMode}
          onSelectDate={openDay}
        />
      ) : !rangeReady ? (
        <div className="text-center py-12 text-muted-foreground">
          Choose a start and end date, then press Apply.
        </div>
      ) : nothingSelected ? (
        <div className="text-center py-12 text-muted-foreground">Select at least one strategy.</div>
      ) : dailyQuery.isLoading ? (
        <div className="flex items-center justify-center py-12">
          <Loader2 className="h-8 w-8 animate-spin" />
        </div>
      ) : dailyError ? (
        <div className="text-center py-12 text-muted-foreground">{dailyError}</div>
      ) : !daily || daily.trades_count === 0 ? (
        <EmptyState
          icon={Gauge}
          title={daily?.mode === 'live' ? 'No Live trades yet' : 'No Sandbox trades in this range'}
          description="Metrics appear once a strategy has at least one closed (exited) trade in the selected period. Sandbox and Live trades are never combined: switch mode to see the other."
        />
      ) : (
        <>
          <ChargeBasesCard bases={daily} formatCurrency={formatCurrency} />
          {isToday ? (
            <SessionSummary daily={daily} formatCurrency={formatCurrency} />
          ) : (
            <>
              <ProfitabilitySection daily={daily} formatCurrency={formatCurrency} />
              <RiskSection daily={daily} formatCurrency={formatCurrency} />
              <Card>
                <CardHeader>
                  <CardTitle>Equity curve and drawdown (after charges)</CardTitle>
                </CardHeader>
                <CardContent>
                  <EquityDrawdownChart
                    equityCurve={daily.equity_curve ?? []}
                    equityCurveNet={daily.equity_curve_net ?? []}
                    isDarkMode={isDarkMode}
                    formatCurrency={formatCurrency}
                  />
                  <EquityLegend coverage={daily.equity_net_cost_coverage} basis={daily} />
                </CardContent>
              </Card>
              <QualitySection daily={daily} />
              <h2 className="text-sm font-semibold text-muted-foreground pt-2">4. Consistency</h2>
              {daily.insights && (
                <InsightsPanel
                  insights={daily.insights}
                  formatCurrency={formatCurrency}
                  part="consistency"
                  basis={daily}
                />
              )}
              <Card>
                <CardHeader>
                  <CardTitle>Daily P&amp;L (after charges)</CardTitle>
                </CardHeader>
                <CardContent>
                  <CalendarHeatmap
                    dailyPnl={daily.daily_pnl_net ?? []}
                    formatCurrency={formatCurrency}
                    onSelectDay={openDay}
                  />
                </CardContent>
              </Card>
              <ChargesImpactSection daily={daily} formatCurrency={formatCurrency} />
            </>
          )}

          {!isToday &&
            (daily?.charges_estimate_note ?? compareQuery.data?.charges_estimate_note) && (
              <p className="text-xs text-muted-foreground" data-testid="charges-estimate-note">
                {estimateNoteText(
                  daily?.charges_estimate_note ?? compareQuery.data?.charges_estimate_note
                )}
              </p>
            )}
          {!isToday && daily.ratio_warning && (
            <p className="text-xs text-muted-foreground">{daily.ratio_warning}</p>
          )}
          {!isToday && rExcludedText(daily.r_excluded) && (
            <p className="text-xs text-muted-foreground">{rExcludedText(daily.r_excluded)}.</p>
          )}

          {isToday && daily.hold_stats && <HoldStatsRow stats={daily.hold_stats} />}
          {isToday && (
            <SessionTrades
              trades={daily.trades ?? []}
              sessionDate={daily.start_date}
              excursionCovered={daily.excursion_covered ?? 0}
              excursionTotal={daily.excursion_total ?? 0}
              formatCurrency={formatCurrency}
            />
          )}
        </>
      )}

      {isStrategies && !nothingSelected && compareQuery.data?.mode_comparison && (
        <ModeComparisonCard
          data={compareQuery.data.mode_comparison}
          formatCurrency={formatCurrency}
        />
      )}

      {isStrategies && (
        <Card>
          <CardHeader>
            <CardTitle>6. Strategy comparison</CardTitle>
          </CardHeader>
          <CardContent className="py-0">
            {nothingSelected ? (
              <div className="text-center py-12 text-muted-foreground">
                Select at least one strategy.
              </div>
            ) : compareQuery.isLoading ? (
              <div className="flex items-center justify-center py-12">
                <Loader2 className="h-8 w-8 animate-spin" />
              </div>
            ) : strategies.length === 0 ? (
              <EmptyState
                icon={Gauge}
                title="No strategies with closed trades yet"
                description="A strategy appears here once it has at least one closed trade in the selected period."
              />
            ) : (
              <div data-testid="comparison-table">
                <StrategyComparisonTable
                  rows={strategies}
                  selected={filter.include.length === 1 ? filter.include[0] : null}
                  onSelect={(name) => setFilter(onlyStrategy(name))}
                  formatCurrency={formatCurrency}
                />
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {isStrategies && !nothingSelected && daily && daily.trades_count !== 0 && (
        <details className="rounded-lg border p-4 space-y-4" data-testid="performance-detail">
          <summary className="cursor-pointer text-sm font-semibold">
            7. Detail (Sharpe and Sortino, edge check, by symbol, timing, holding time, execution
            and more)
          </summary>
          <div className="space-y-6 pt-4">
            {!isToday && (
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
                {daily.sharpe_ratio == null && (
                  <MetricCard
                    label="Sharpe (net), preliminary"
                    value={
                      preliminaryText(
                        daily.sharpe_preliminary,
                        daily.preliminary_label,
                        daily.sharpe_preliminary_reason
                      ).value
                    }
                    hint={
                      preliminaryText(
                        daily.sharpe_preliminary,
                        daily.preliminary_label,
                        daily.sharpe_preliminary_reason
                      ).hint
                    }
                  />
                )}
                {daily.sortino_ratio == null && (
                  <MetricCard
                    label="Sortino (net), preliminary"
                    value={
                      preliminaryText(
                        daily.sortino_preliminary,
                        daily.preliminary_label,
                        daily.sortino_preliminary_reason
                      ).value
                    }
                    hint={
                      preliminaryText(
                        daily.sortino_preliminary,
                        daily.preliminary_label,
                        daily.sortino_preliminary_reason
                      ).hint
                    }
                  />
                )}
                <MetricCard
                  label="Sharpe (net)"
                  value={fmtRatio(daily.sharpe_ratio)}
                  hint={
                    daily.sharpe_ratio == null
                      ? 'not enough sessions'
                      : `after charges, daily, ${daily.ratio_trades ?? 0} of ${daily.ratio_trades_total ?? 0} trades with ${knownChargesWord(daily)} charges`
                  }
                />
                <MetricCard
                  label="Sortino (net)"
                  value={fmtRatio(daily.sortino_ratio)}
                  hint={
                    daily.sortino_ratio == null
                      ? 'not enough sessions'
                      : `after charges, daily, ${daily.ratio_trades ?? 0} of ${daily.ratio_trades_total ?? 0} trades with ${knownChargesWord(daily)} charges`
                  }
                />
                <MetricCard
                  label="Entry slippage"
                  value={daily.entry_slippage == null ? '—' : formatCurrency(daily.entry_slippage)}
                  hint={
                    daily.entry_slippage_bps == null
                      ? slippageHint(daily)
                      : `${daily.entry_slippage_bps.toFixed(1)} bps, ${slippageHint(daily)}`
                  }
                />
                <MetricCard
                  label="Avg win (before charges)"
                  value={formatCurrency(daily.avg_win ?? 0)}
                />
                <MetricCard
                  label="Avg loss (before charges)"
                  value={formatCurrency(daily.avg_loss ?? 0)}
                />
              </div>
            )}
            {!isToday && <EdgeCheckCard daily={daily} formatCurrency={formatCurrency} />}
            {!isToday && daily.hold_stats && <HoldStatsRow stats={daily.hold_stats} />}
            {!isToday && daily.insights && (
              <InsightsPanel
                insights={daily.insights}
                formatCurrency={formatCurrency}
                part="detail"
                basis={daily}
              />
            )}
            {!isToday && (
              <ExcursionCard
                strategy={filter}
                period={period}
                range={range}
                enabled={queriesEnabled}
              />
            )}
            <BrokerChargesCard
              rows={daily.by_broker ?? []}
              assumed={daily.fee_basis_assumed ?? false}
              basis={daily}
              formatCurrency={formatCurrency}
            />
            {!isToday && (
              <Card>
                <CardHeader>
                  <CardTitle>P&amp;L by symbol (before charges)</CardTitle>
                </CardHeader>
                <CardContent>
                  <div className="grid gap-6 md:grid-cols-2">
                    <SymbolTable
                      title="Top contributors"
                      rows={bySymbol.filter((r) => r.net_pnl > 0).slice(0, 5)}
                      formatCurrency={formatCurrency}
                    />
                    <SymbolTable
                      title="Biggest detractors"
                      rows={bySymbol
                        .filter((r) => r.net_pnl < 0)
                        .slice(-5)
                        .reverse()}
                      formatCurrency={formatCurrency}
                    />
                  </div>
                </CardContent>
              </Card>
            )}
            <HoldBuckets rows={daily.by_hold_bucket ?? []} formatCurrency={formatCurrency} />
            <CloseBreakdowns
              byEntryHour={daily.by_entry_hour ?? []}
              byHour={daily.by_hour ?? []}
              byWeekday={daily.by_weekday ?? []}
              formatCurrency={formatCurrency}
            />
            {!isToday && (
              <MarketStateCard
                source="strategy"
                period={period}
                range={range}
                filter={filter}
                clientMode={clientMode}
                enabled={queriesEnabled}
                formatCurrency={formatCurrency}
              />
            )}
            {!isToday && !nothingSelected && compareQuery.data && strategies.length > 0 && (
              <PortfolioComparison data={compareQuery.data} formatCurrency={formatCurrency} />
            )}
          </div>
        </details>
      )}
      {isStrategies && <StrategyReports />}
    </div>
  )
}
