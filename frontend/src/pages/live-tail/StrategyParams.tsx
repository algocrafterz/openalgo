import type { ParamItem, ParamsBlock } from '@/api/liveTail'

function Row({ i }: { i: ParamItem }) {
  return (
    <tr className={i.changed ? 'bg-amber-100 dark:bg-amber-950/40' : ''} title={i.note}>
      <td className="pr-3 text-muted-foreground">{i.label}</td>
      <td className={i.changed ? 'font-bold' : ''}>
        {i.value}
        {i.changed && <span className="ml-2 font-normal text-amber-800 text-xs">was {i.prev}</span>}
      </td>
    </tr>
  )
}

/** Read-only strip: the tail parameters in force on the selected day, with changes vs the previous day. */
export function StrategyParams({ params }: { params: ParamsBlock | null }) {
  if (!params) {
    return (
      <div className="rounded-md border px-3 py-2 text-muted-foreground text-xs">
        Strategy parameters could not be loaded.
      </div>
    )
  }
  const recorded = params.source !== 'not_recorded'
  const groups = ['Engine', 'Page']
  return (
    <details className="rounded-md border bg-muted/20 px-3 py-2">
      <summary className="flex cursor-pointer flex-wrap items-center gap-x-3 gap-y-1 text-sm">
        <span className="font-semibold">Strategy parameters</span>
        <span className="text-muted-foreground text-xs">{params.summary}</span>
        {recorded && params.prev_day && (
          <span
            className={`rounded px-1.5 py-0.5 text-xs ${
              params.changed_count > 0
                ? 'bg-amber-200 font-semibold text-amber-900'
                : 'bg-muted text-muted-foreground'
            }`}
          >
            {params.changed_count > 0
              ? `${params.changed_count} changed vs ${params.prev_day}`
              : `no change vs ${params.prev_day}`}
          </span>
        )}
        {params.intraday.length > 0 && (
          <span className="rounded bg-amber-200 px-1.5 py-0.5 text-amber-900 text-xs">
            {params.intraday.length} intraday change{params.intraday.length > 1 ? 's' : ''}
          </span>
        )}
        {params.hash && (
          <span className="font-mono text-muted-foreground text-xs">v {params.hash}</span>
        )}
      </summary>
      <div className="mt-2 space-y-2 text-xs">
        <div className="text-muted-foreground">
          {params.day}: {params.source_label}
          {params.taken_at ? ` (last version ${params.taken_at})` : ''}
          {params.source === 'git' &&
            ' (page settings and code-level values are not in git history)'}
          {params.prev_day &&
            params.prev_source === 'git' &&
            ` | compared with ${params.prev_day} from git`}
        </div>
        {!recorded && (
          <div className="rounded border border-dashed p-2">
            Not recorded: no snapshot was taken on this date and git has no config for it.
          </div>
        )}
        {recorded && (
          <div className="grid gap-x-8 gap-y-2 md:grid-cols-2">
            {groups.map((g) => {
              const rows = params.items.filter((i) => i.group === g)
              if (rows.length === 0) return null
              return (
                <table key={g} className="w-full">
                  <caption className="pb-1 text-left font-medium">
                    {g === 'Engine' ? 'Engine (config.yaml)' : 'This page'}
                  </caption>
                  <tbody>
                    {rows.map((i) => (
                      <Row key={i.key} i={i} />
                    ))}
                  </tbody>
                </table>
              )
            })}
          </div>
        )}
        {params.intraday.length > 0 && (
          <div className="text-amber-800">
            Changed during the day:{' '}
            {params.intraday
              .map(
                (v) =>
                  `${v.taken_at.slice(11, 16)} ${v.changes.map((c) => `${c.label} ${c.from} -> ${c.to}`).join(', ') || 'values changed'}`
              )
              .join('; ')}
          </div>
        )}
      </div>
    </details>
  )
}
