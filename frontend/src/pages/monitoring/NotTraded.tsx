import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, FileX, RefreshCw, X } from 'lucide-react'
import { Fragment, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router'
import { type NotTradedRow, type NotTradedStatus, notTradedApi } from '@/api/notTraded'
import { StatusBadge, TONE_TEXT } from '@/components/ops/StatusBadge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  ANY,
  categoriesOf,
  filterByCategory,
  formatPrice,
  modeLabel,
  parseDay,
  STATUS_BADGE,
  STATUS_ORDER,
  TOTALS_BASIS,
  timeSpan,
  todayIST,
  totalsLine,
  unavailableText,
} from '@/lib/notTraded'

function FilterSelect({
  label,
  value,
  onChange,
  anyLabel,
  options,
  width = 'w-44',
}: {
  label: string
  value: string
  onChange: (v: string) => void
  anyLabel: string
  options: { value: string; label: string }[]
  width?: string
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger className={width} aria-label={label}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ANY}>{anyLabel}</SelectItem>
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value}>
            {o.label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

function GroupDetail({ row }: { row: NotTradedRow }) {
  return (
    <div className="space-y-1 text-[14px]">
      {row.detail && (
        <div>
          <span className="text-muted-foreground">Stored reason: </span>
          <span className="break-words">{row.detail}</span>
        </div>
      )}
      <div>
        <span className="text-muted-foreground">
          {row.count > 1 ? `Log row numbers (${row.count} rows): ` : 'Log row number: '}
        </span>
        <span className="tabular-nums">{row.ids.join(', ')}</span>
      </div>
      <div>
        <span className="text-muted-foreground">Signal ids: </span>
        <span className="break-all">
          {row.sig_ids.length > 0 ? row.sig_ids.join(', ') : 'not recorded'}
        </span>
      </div>
      {row.count > 1 && (
        <div className="text-muted-foreground">
          Grouped because every field is identical and the rows arrived within 60 seconds of the
          first one.
        </div>
      )}
    </div>
  )
}

export default function NotTraded() {
  const [params, setParams] = useSearchParams()
  const today = todayIST()
  const day = parseDay(params.get('day'), today)
  const strategy = params.get('strategy') ?? ANY
  const status = params.get('status') ?? ANY
  const category = params.get('category') ?? ANY
  const [open, setOpen] = useState<Set<string>>(new Set())

  const setParam = (key: string, value: string, empty: string) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        if (!value || value === empty) next.delete(key)
        else next.set(key, value)
        return next
      },
      { replace: true }
    )

  const { data, isLoading, error, refetch, isFetching } = useQuery({
    queryKey: ['not-traded', day, strategy, status],
    queryFn: () =>
      notTradedApi.get({
        day,
        strategy: strategy === ANY ? undefined : strategy,
        status: status === ANY ? undefined : status,
      }),
    // Signals land through the trading day; a past day cannot change.
    refetchInterval: day === today ? 60_000 : false,
  })

  const categories = useMemo(() => categoriesOf(data?.rows ?? []), [data?.rows])
  const shown = useMemo(() => filterByCategory(data?.rows ?? [], category), [data?.rows, category])
  const line = data?.available ? totalsLine(data.totals, day === today, day, strategy) : null
  const filtering = strategy !== ANY || status !== ANY || category !== ANY
  const keyOf = (r: NotTradedRow) => `${r.ids[0]}`

  const toggle = (k: string) =>
    setOpen((prev) => {
      const next = new Set(prev)
      if (next.has(k)) next.delete(k)
      else next.add(k)
      return next
    })

  return (
    <div className="py-6 space-y-5">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold flex items-center gap-2">
            <FileX className="h-6 w-6" />
            Not Traded Signals
          </h1>
          <p className="text-muted-foreground mt-1">
            Signals that did not become a successful trade, in Sandbox or Live: declined before an
            order was sent, or the order failed. Read-only.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => refetch()} disabled={isFetching}>
          <RefreshCw className={`h-4 w-4 mr-2 ${isFetching ? 'animate-spin' : ''}`} />
          Refresh
        </Button>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Input
          type="date"
          value={day}
          max={today}
          aria-label="Day"
          className="w-44"
          onChange={(e) => setParam('day', parseDay(e.target.value, today), today)}
        />
        {day !== today && (
          <Button variant="outline" size="sm" onClick={() => setParam('day', today, today)}>
            Today
          </Button>
        )}
        <FilterSelect
          label="Strategy"
          value={strategy}
          onChange={(v) => setParam('strategy', v, ANY)}
          anyLabel="Any strategy"
          options={(data?.strategies ?? []).map((s) => ({ value: s, label: s }))}
          width="w-52"
        />
        <FilterSelect
          label="Status"
          value={status}
          onChange={(v) => setParam('status', v, ANY)}
          anyLabel="Any status"
          options={STATUS_ORDER.map((s) => ({ value: s, label: STATUS_BADGE[s].label }))}
        />
        <FilterSelect
          label="Reason"
          value={category}
          onChange={(v) => setParam('category', v, ANY)}
          anyLabel="Any reason"
          options={categories.map((c) => ({
            value: c.category,
            label: `${c.category} (${c.rows})`,
          }))}
          width="w-64"
        />
        {filtering && (
          <Button
            variant="ghost"
            size="sm"
            onClick={() =>
              setParams(
                (prev) => {
                  const next = new URLSearchParams(prev)
                  for (const k of ['strategy', 'status', 'category']) next.delete(k)
                  return next
                },
                { replace: true }
              )
            }
          >
            <X className="h-4 w-4 mr-1" />
            Clear
          </Button>
        )}
      </div>

      {line && (
        <p className="text-[15px] font-medium" title={TOTALS_BASIS}>
          {line}
          <span className="ml-2 text-[13px] font-normal text-muted-foreground">
            (log rows; hover for the basis)
          </span>
        </p>
      )}

      {isLoading ? (
        <Skeleton className="h-64 w-full" />
      ) : error ? (
        <Card>
          <CardContent className="pt-6 text-[15px]">{(error as Error).message}</CardContent>
        </Card>
      ) : !data?.available ? (
        <Card>
          <CardContent className="pt-6 text-[15px]">
            {unavailableText(data?.unavailable_reason ?? null)}
          </CardContent>
        </Card>
      ) : shown.length === 0 ? (
        <Card>
          <CardContent className="pt-6 text-[15px] text-muted-foreground">
            {filtering
              ? 'No signal matches these filters. Clear them to see the whole day.'
              : 'No signals were declined or failed on this day.'}
          </CardContent>
        </Card>
      ) : (
        <div className="rounded-lg border bg-card">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-8" />
                <TableHead>Time (IST)</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Strategy</TableHead>
                <TableHead>Symbol</TableHead>
                <TableHead>Direction</TableHead>
                <TableHead className="text-right">Entry</TableHead>
                <TableHead className="text-right">Stop</TableHead>
                <TableHead className="text-right">Target</TableHead>
                <TableHead className="min-w-[14rem]">Reason</TableHead>
                <TableHead className="text-right">Count</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {shown.map((row) => {
                const k = keyOf(row)
                const expanded = open.has(k)
                const badge = STATUS_BADGE[row.status as NotTradedStatus]
                return (
                  <Fragment key={k}>
                    <TableRow
                      className="cursor-pointer"
                      onClick={() => toggle(k)}
                      aria-expanded={expanded}
                    >
                      <TableCell>
                        <button
                          type="button"
                          aria-label={expanded ? 'Hide details' : 'Show details'}
                          aria-expanded={expanded}
                          onClick={(e) => {
                            e.stopPropagation()
                            toggle(k)
                          }}
                        >
                          {expanded ? (
                            <ChevronDown className="h-4 w-4" />
                          ) : (
                            <ChevronRight className="h-4 w-4" />
                          )}
                        </button>
                      </TableCell>
                      <TableCell className="whitespace-nowrap tabular-nums">
                        {timeSpan(row)}
                      </TableCell>
                      <TableCell>
                        <StatusBadge tone={badge?.tone ?? 'idle'}>
                          {badge?.label ?? row.status}
                        </StatusBadge>
                      </TableCell>
                      <TableCell>
                        <div>{row.strategy}</div>
                        <div className={`text-[13px] ${TONE_TEXT.idle}`}>
                          {modeLabel(row.trade_mode)}
                        </div>
                      </TableCell>
                      <TableCell className="font-medium">{row.symbol}</TableCell>
                      <TableCell>{row.direction}</TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatPrice(row.entry)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatPrice(row.sl)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatPrice(row.tp)}
                      </TableCell>
                      <TableCell className="whitespace-normal">
                        <div>{row.reason}</div>
                        <div className={`text-[13px] ${TONE_TEXT.idle}`}>{row.category}</div>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {row.count > 1 ? `${row.count} rows` : '1'}
                      </TableCell>
                    </TableRow>
                    {expanded && (
                      <TableRow>
                        <TableCell />
                        <TableCell colSpan={10} className="whitespace-normal bg-muted/30">
                          <GroupDetail row={row} />
                        </TableCell>
                      </TableRow>
                    )}
                  </Fragment>
                )
              })}
            </TableBody>
          </Table>
        </div>
      )}

      {data?.available && data.truncated && (
        <p className="text-[14px] text-amber-600 dark:text-amber-400">
          This day has more than {data.row_limit} rows. Only the first {data.row_limit} (oldest
          first) are shown. Pick a strategy or a status to narrow it. The Reason filter only applies
          to the rows shown, so it can miss matching rows in the rest of the day.
        </p>
      )}
      {data?.available && data.rows.length > 0 && (
        <p className="text-[13px] text-muted-foreground">
          {data.totals.groups} lines for {data.totals.rows_shown} log rows shown. Rows are grouped
          only when every field matches and they arrived within 60 seconds of the first.
        </p>
      )}
    </div>
  )
}
