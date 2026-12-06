import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, ClipboardCheck, Loader2 } from 'lucide-react'
import { useState } from 'react'
import {
  type DateRange,
  type EvaluationComponent,
  type EvaluationMode,
  type EvaluationModeBlock,
  type EvaluationVerdict,
  type PerformancePeriod,
  type StrategyEvaluation,
  strategyPnlApi,
} from '@/api/strategyPnl'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { EmptyState } from '@/components/ui/empty-state'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import type { StrategyFilter } from '@/lib/strategyFilter'
import { cn } from '@/lib/utils'

export const MARKET_STATE_ANCHOR = 'market-state-card'

export const EVALUATION_DISCLAIMER =
  'Decision support only. This score does not promote or change any strategy.'

const MODE_OPTIONS: { value: EvaluationMode; label: string }[] = [
  { value: 'analyze', label: 'Sandbox' },
  { value: 'live', label: 'Live' },
  { value: 'both', label: 'Both' },
]

const VERDICT_STYLE: Record<EvaluationVerdict, string> = {
  Strong: 'bg-green-600 text-white hover:bg-green-600',
  Promising: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400',
  Mixed: 'bg-amber-500/15 text-amber-700 dark:text-amber-400',
  Weak: 'bg-red-500/15 text-red-700 dark:text-red-400',
  'Not assessed': 'bg-muted text-muted-foreground',
}

const MIN_TRADES_TO_SCORE = 10

function ModeSelector({
  value,
  onChange,
}: {
  value: EvaluationMode
  onChange: (mode: EvaluationMode) => void
}) {
  return (
    <fieldset className="m-0 inline-flex min-w-0 rounded-md border p-0.5">
      <legend className="sr-only">Scorecard mode</legend>
      {MODE_OPTIONS.map((option) => {
        const selected = option.value === value
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={selected}
            onClick={() => onChange(option.value)}
            className={cn(
              'rounded px-3 py-1 text-sm font-medium transition-colors',
              selected ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'
            )}
          >
            {option.label}
          </button>
        )
      })}
    </fieldset>
  )
}

export function VerdictBadge({ verdict }: { verdict: EvaluationVerdict }) {
  return <Badge className={cn('border-transparent', VERDICT_STYLE[verdict])}>{verdict}</Badge>
}

function formatPoints(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toFixed(1)
}

function ComponentBar({ component }: { component: EvaluationComponent }) {
  const notAssessed = component.status === 'not_assessed'
  const percent = component.max > 0 ? Math.min(100, (component.points / component.max) * 100) : 0
  let caption: string
  if (notAssessed) caption = 'Not assessed'
  else if (component.rescaled) {
    caption = `${formatPoints(component.points)} of ${formatPoints(component.max)} points (from ${formatPoints(component.available_points)} assessed)`
  } else caption = `${formatPoints(component.points)} of ${formatPoints(component.max)} points`
  return (
    <div className="min-w-[96px]" data-testid={`evaluation-component-${component.name}`}>
      <div className="text-[11px] text-muted-foreground">{component.label}</div>
      <div className="h-1.5 w-full rounded bg-muted" aria-hidden="true">
        <div
          className={cn('h-1.5 rounded', notAssessed ? 'bg-transparent' : 'bg-primary')}
          style={{ width: `${percent}%` }}
        />
      </div>
      <div className="text-[11px]">{caption}</div>
    </div>
  )
}

function isCapped(row: StrategyEvaluation): boolean {
  return row.score_verdict !== null && row.score_verdict !== row.verdict && row.caps.length > 0
}

function BulletList({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null
  return (
    <div>
      <h5 className="text-xs font-semibold uppercase text-muted-foreground">{title}</h5>
      <ul className="list-disc pl-5 text-sm">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </div>
  )
}

function Detail({ row }: { row: StrategyEvaluation }) {
  const assessed = row.verdict !== 'Not assessed'
  return (
    <div className="space-y-3 py-2" data-testid={`evaluation-detail-${row.mode}-${row.strategy}`}>
      <p className="text-sm">{row.assessment}</p>
      <div className="grid gap-3 md:grid-cols-2">
        <BulletList title="Strengths" items={row.strengths} />
        <BulletList title="Concerns" items={row.concerns} />
      </div>
      <BulletList title="Warnings" items={row.warnings} />
      {assessed && (
        <div className="space-y-2">
          <h5 className="text-xs font-semibold uppercase text-muted-foreground">Score breakdown</h5>
          {row.components.map((component) => (
            <div key={component.name}>
              <div className="text-sm font-medium">
                {component.label}:{' '}
                {component.status === 'not_assessed'
                  ? 'Not assessed'
                  : `${formatPoints(component.points)} of ${formatPoints(component.max)} points`}
              </div>
              <ul className="pl-3 text-sm text-muted-foreground">
                {component.sub_inputs.map((sub) => (
                  <li key={sub.name}>
                    {sub.label}: {sub.available ? (sub.value_text ?? 'recorded') : 'not available'}
                    {sub.available && ` (${formatPoints(sub.points)} of ${formatPoints(sub.max)})`}
                    {sub.unverified && (
                      <Badge variant="outline" className="ml-2">
                        Unverified
                      </Badge>
                    )}
                    {sub.note && <span className="ml-2 text-xs">{sub.note}</span>}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
      <p className="text-xs text-muted-foreground">Basis: {row.basis}.</p>
    </div>
  )
}

function StrategyRow({ row }: { row: StrategyEvaluation }) {
  const [open, setOpen] = useState(false)
  const notAssessed = row.verdict === 'Not assessed'
  const key = `${row.mode}-${row.strategy}`
  return (
    <>
      <TableRow data-testid={`evaluation-row-${key}`}>
        <TableCell className="font-medium align-top">
          <button
            type="button"
            className="flex items-center gap-1 text-left"
            aria-expanded={open}
            aria-label={`${open ? 'Hide' : 'Show'} details for ${row.strategy}`}
            onClick={() => setOpen((v) => !v)}
          >
            {open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
            {row.strategy}
          </button>
        </TableCell>
        <TableCell className="align-top font-mono">
          {row.total === null ? '\u2014' : row.total}
        </TableCell>
        <TableCell className="align-top">
          <VerdictBadge verdict={row.verdict} />
          {isCapped(row) && (
            <div className="mt-1 max-w-[260px] text-xs text-muted-foreground">
              Capped at {row.verdict}: {row.caps[0]}
            </div>
          )}
          {notAssessed && (
            <div className="mt-1 max-w-[260px] text-xs text-muted-foreground">
              Not assessed: fewer than {MIN_TRADES_TO_SCORE} trades ({row.sample.trades})
            </div>
          )}
        </TableCell>
        <TableCell className="align-top">{row.confidence}</TableCell>
        <TableCell className="align-top font-mono text-sm">
          {row.sample.trades} trades / {row.sample.own_sessions} sessions
        </TableCell>
        <TableCell className="align-top">
          {notAssessed ? (
            <span className="text-xs text-muted-foreground">Not assessed</span>
          ) : (
            <div className="grid grid-cols-2 gap-2 lg:grid-cols-5">
              {row.components.map((component) => (
                <ComponentBar key={component.name} component={component} />
              ))}
            </div>
          )}
        </TableCell>
      </TableRow>
      {open && (
        <TableRow>
          <TableCell colSpan={6}>
            <Detail row={row} />
          </TableCell>
        </TableRow>
      )}
    </>
  )
}

function ModePanel({ block, title }: { block: EvaluationModeBlock; title: string }) {
  const shortWindow = block.strategies.find((s) => s.sample.window.short)
  return (
    <section
      className="min-w-0 space-y-3"
      aria-label={`${title} scorecard`}
      data-testid={`evaluation-panel-${block.mode}`}
    >
      <h4 className="text-sm font-semibold">{title}</h4>
      {block.note && <p className="text-xs text-muted-foreground">{block.note}</p>}
      {shortWindow && (
        <p className="text-xs text-amber-700 dark:text-amber-400" role="note">
          Short window ({shortWindow.sample.window.start} to {shortWindow.sample.window.end}). A few
          sessions say little about a strategy; read these scores with care.
        </p>
      )}
      {block.strategies.length === 0 ? (
        <EmptyState
          icon={ClipboardCheck}
          title={`No ${title} trades to score`}
          description="A strategy is scored once it has closed trades in the selected period."
        />
      ) : (
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Strategy</TableHead>
                <TableHead>Score</TableHead>
                <TableHead>Verdict</TableHead>
                <TableHead>Confidence</TableHead>
                <TableHead>Sample</TableHead>
                <TableHead>Components</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {block.strategies.map((row) => (
                <StrategyRow key={row.strategy} row={row} />
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </section>
  )
}

/** Read-only Strategy Evaluation Score. Its mode choice is its own and never moves the page. */
export function StrategyEvaluationCard({
  period,
  range,
  filter,
  clientMode,
  enabled = true,
}: {
  period: PerformancePeriod
  range?: DateRange
  filter?: StrategyFilter
  clientMode: 'live' | 'analyze'
  enabled?: boolean
}) {
  // Starts at the app's mode, then belongs to this card alone.
  const [mode, setMode] = useState<EvaluationMode>(clientMode)
  const query = useQuery({
    queryKey: ['strategy-evaluation', mode, filter, period, range?.start, range?.end],
    queryFn: () => strategyPnlApi.evaluation(mode, period, range, filter),
    enabled,
  })
  const data = query.data

  let body: React.ReactNode
  if (query.isLoading) {
    body = (
      <output className="flex items-center justify-center py-8">
        <Loader2 className="h-6 w-6 animate-spin" />
        <span className="sr-only">Loading the scorecard</span>
      </output>
    )
  } else if (query.isError || !data || data.status === 'error') {
    body = (
      <p className="py-6 text-center text-sm text-muted-foreground" role="alert">
        {data?.message ?? 'Could not load the strategy scorecard. Please try again.'}
      </p>
    )
  } else {
    const panels: { block: EvaluationModeBlock; title: string }[] = []
    if (data.modes?.analyze) panels.push({ block: data.modes.analyze, title: 'Sandbox' })
    if (data.modes?.live) panels.push({ block: data.modes.live, title: 'Live' })
    body =
      panels.length === 0 ? (
        <EmptyState
          icon={ClipboardCheck}
          title="No strategies to score"
          description="A strategy is scored once it has closed trades in the selected period."
        />
      ) : (
        <div
          className={cn('grid gap-6', panels.length > 1 && 'lg:grid-cols-2')}
          data-testid="evaluation-panels"
        >
          {panels.map((panel) => (
            <ModePanel key={panel.block.mode} block={panel.block} title={panel.title} />
          ))}
        </div>
      )
  }

  const differs = mode !== clientMode

  return (
    <Card data-testid="strategy-evaluation-card">
      <CardHeader className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <CardTitle>Strategy Evaluation</CardTitle>
          <ModeSelector value={mode} onChange={setMode} />
        </div>
        {differs && (
          <p className="text-xs text-muted-foreground" data-testid="evaluation-mode-note">
            Scorecard mode is independent of the app mode toggle.
          </p>
        )}
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="text-sm text-muted-foreground">
          {EVALUATION_DISCLAIMER} Scores are measured net after estimated charges for the period
          chosen above. Sandbox and Live are scored apart and never combined.
        </p>
        <p className="text-xs text-muted-foreground">
          Market conditions for recent performance are shown in the{' '}
          <a
            href={`#${MARKET_STATE_ANCHOR}`}
            className="underline"
            onClick={(event) => {
              const target = document.getElementById(MARKET_STATE_ANCHOR)
              if (target) {
                event.preventDefault()
                target.scrollIntoView({ behavior: 'smooth', block: 'start' })
              }
            }}
          >
            Market State Analysis card
          </a>{' '}
          on this page, as supporting context only.
        </p>
        {body}
      </CardContent>
    </Card>
  )
}
