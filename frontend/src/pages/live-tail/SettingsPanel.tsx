import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { type LiveTailSettings, liveTailApi, type SettingKey } from '@/api/liveTail'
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

const FIELDS: { key: SettingKey; label: string; unit: string; hint: string }[] = [
  {
    key: 'risk_pct',
    label: 'Risk per trade',
    unit: '% of capital',
    hint: 'size = capital x risk% / SL distance',
  },
  { key: 'max_qty', label: 'Max quantity', unit: 'shares', hint: 'hard cap per order' },
  { key: 'max_order_value', label: 'Max order value', unit: 'Rs', hint: 'hard cap per order' },
  {
    key: 'daily_loss_limit',
    label: 'Daily loss limit',
    unit: 'Rs',
    hint: 'blank = default 2 x one-trade risk of day-start capital',
  },
  {
    key: 'max_orders_per_day',
    label: 'Max live orders / day',
    unit: 'orders',
    hint: 'counts LIVE entries only',
  },
]

/** The dry-run / live banner with its switch. Always visible at the top of the page. */
export function ModeBanner({ settings }: { settings: LiveTailSettings | undefined }) {
  const qc = useQueryClient()
  const [askLive, setAskLive] = useState(false)
  const [typed, setTyped] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const live = settings?.mode === 'LIVE'
  const forced = !!settings?.forced_dry_run

  const mode = useMutation({
    mutationFn: (p: { mode: 'DRY_RUN' | 'LIVE'; confirm: string }) =>
      liveTailApi.setMode(p.mode, p.confirm),
    onSuccess: () => {
      setAskLive(false)
      setTyped('')
      setErr(null)
      qc.invalidateQueries({ queryKey: ['live-tail-settings'] })
      qc.invalidateQueries({ queryKey: ['live-tail'] })
    },
    onError: (e: Error) => setErr(e.message),
  })

  return (
    <>
      <div
        className={`flex flex-wrap items-center gap-3 rounded-md border-2 px-3 py-2 ${
          live
            ? 'border-red-600 bg-red-600 text-white'
            : 'border-amber-500 bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200'
        }`}
      >
        <span className="font-bold text-lg">{live ? 'LIVE' : 'DRY-RUN'}</span>
        <span className="text-sm">
          {live
            ? 'Buttons send REAL Flattrade limit orders plus a stop. Independent of OpenAlgo paper mode.'
            : 'Buttons only record the order; nothing is sent to the broker. Independent of OpenAlgo paper mode.'}
          {forced &&
            ' FORCED DRY-RUN by the server (LIVE_TAIL_FORCE_DRY_RUN): LIVE cannot be selected.'}
        </span>
        <div className="ml-auto flex items-center gap-2">
          {live ? (
            <Button
              size="sm"
              variant="secondary"
              disabled={mode.isPending}
              onClick={() => mode.mutate({ mode: 'DRY_RUN', confirm: '' })}
            >
              Switch to DRY-RUN
            </Button>
          ) : (
            <Button
              size="sm"
              variant="destructive"
              disabled={forced || !settings}
              title={
                forced
                  ? 'Server forces dry-run (LIVE_TAIL_FORCE_DRY_RUN)'
                  : 'Go live (asks to confirm)'
              }
              onClick={() => {
                setErr(null)
                setAskLive(true)
              }}
            >
              Switch to LIVE
            </Button>
          )}
        </div>
      </div>
      {err && !askLive && <div className="text-red-600 text-sm">{err}</div>}
      <Dialog open={askLive} onOpenChange={(o) => !o && !mode.isPending && setAskLive(false)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Switch to LIVE trading?</DialogTitle>
            <DialogDescription>
              From now on the signal buttons place real Flattrade orders with real money, each
              followed by a stop order. The switch is saved, audit-logged with the time, and stays
              until you switch back. Type LIVE to confirm.
            </DialogDescription>
          </DialogHeader>
          <Input
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder="LIVE"
            autoComplete="off"
            aria-label="Type LIVE to confirm"
          />
          {err && <div className="text-red-600 text-sm">{err}</div>}
          <DialogFooter>
            <Button variant="outline" onClick={() => setAskLive(false)} disabled={mode.isPending}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={typed.trim() !== 'LIVE' || mode.isPending}
              onClick={() => mode.mutate({ mode: 'LIVE', confirm: typed.trim() })}
            >
              {mode.isPending ? 'Switching...' : 'Go LIVE'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}

/** Risk settings: defaults vs effective, saved in db/live_tail.db. */
export function SettingsPanel({ settings }: { settings: LiveTailSettings | undefined }) {
  const qc = useQueryClient()
  const [draft, setDraft] = useState<Partial<Record<SettingKey, string>>>({})
  const [msg, setMsg] = useState<string | null>(null)
  const save = useMutation({
    mutationFn: (body: Partial<Record<SettingKey, number | null | 'default'>>) =>
      liveTailApi.saveSettings(body),
    onSuccess: (r) => {
      setMsg(r.message)
      setDraft({})
      qc.invalidateQueries({ queryKey: ['live-tail-settings'] })
      qc.invalidateQueries({ queryKey: ['live-tail'] })
    },
    onError: (e: Error) => setMsg(e.message),
  })
  if (!settings) return null

  const submit = () => {
    const body: Partial<Record<SettingKey, number | null | 'default'>> = {}
    for (const f of FIELDS) {
      const raw = draft[f.key]
      if (raw === undefined) continue
      if (raw.trim() === '') body[f.key] = f.key === 'daily_loss_limit' ? null : 'default'
      else body[f.key] = Number(raw)
    }
    if (Object.keys(body).length === 0) return setMsg('Nothing changed.')
    setMsg(null)
    save.mutate(body)
  }

  return (
    <div className="space-y-2 text-sm">
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <thead className="text-muted-foreground text-xs">
            <tr>
              <th className="py-1 pr-2">Setting</th>
              <th className="pr-2">Default</th>
              <th className="pr-2">Effective</th>
              <th className="pr-2">Set to</th>
              <th>Range / note</th>
            </tr>
          </thead>
          <tbody>
            {FIELDS.map((f) => {
              const [lo, hi] = settings.bounds[f.key]
              return (
                <tr key={f.key} className="border-t">
                  <td className="py-1 pr-2">{f.label}</td>
                  <td className="pr-2">{settings.defaults[f.key] ?? 'auto'}</td>
                  <td className="pr-2 font-semibold">
                    {settings.effective[f.key] ?? 'auto'} {f.unit}
                    {settings.stored[f.key] != null && (
                      <span className="ml-1 text-xs text-muted-foreground">(saved)</span>
                    )}
                  </td>
                  <td className="pr-2">
                    <Input
                      className="h-8 w-28"
                      inputMode="decimal"
                      placeholder={f.key === 'daily_loss_limit' ? 'auto' : 'default'}
                      value={draft[f.key] ?? ''}
                      onChange={(e) => setDraft((d) => ({ ...d, [f.key]: e.target.value }))}
                      aria-label={f.label}
                    />
                  </td>
                  <td className="text-muted-foreground text-xs">
                    {lo} to {hi}. {f.hint}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <div className="flex items-center gap-2">
        <Button size="sm" onClick={submit} disabled={save.isPending}>
          Save settings
        </Button>
        <span className="text-muted-foreground text-xs">
          Blank = back to the default. Env values (LIVE_TAIL_*) are only the initial defaults. Every
          change is audit-logged.
        </span>
        {msg && <span className="text-xs">{msg}</span>}
      </div>
      <details className="text-xs">
        <summary className="cursor-pointer text-muted-foreground">
          Grade rules {settings.grade_config_version ?? ''} (heuristic, not a proven edge)
        </summary>
        <div className="mt-1 text-muted-foreground">
          Each signal is graded once, when the tail forms, and that grade is frozen: it never
          changes and is never re-graded. A change to these rules applies to new signals only. Live
          price drift, remaining reward and paper-engine status are shown as separate warnings and
          are not part of the grade.
        </div>
        <div className="mt-1 grid gap-x-6 md:grid-cols-2">
          <div>
            A: score &gt;= {settings.grade_config.a_min_score} (size{' '}
            {settings.grade_config.size_mult.A * 100}%). B: score &gt;={' '}
            {settings.grade_config.b_min_score} (size {settings.grade_config.size_mult.B * 100}%).
            C: below, ignored; override sizes {settings.grade_config.c_override_mult * 100}%.
          </div>
          <div>
            Weights:{' '}
            {Object.entries(settings.grade_config.weights)
              .map(([k, v]) => `${k} ${v > 0 ? '+' : ''}${v}`)
              .join(', ')}
          </div>
        </div>
      </details>
      <details className="text-xs">
        <summary className="cursor-pointer text-muted-foreground">Settings audit log</summary>
        <div className="mt-1 space-y-0.5">
          {settings.audit.length === 0 && <div>No changes yet.</div>}
          {settings.audit.map((a) => (
            <div key={a.id}>
              {a.ts} {a.username ?? '?'} {a.key}: {a.old_value ?? 'default'} to{' '}
              {a.new_value ?? 'default'}
            </div>
          ))}
        </div>
      </details>
    </div>
  )
}
