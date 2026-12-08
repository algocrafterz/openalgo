# Query recipes (read-only)

One script, `dpr.py`, for one IST day. Save the block below to `$TMPDIR/dpr.py` and run from the repo root:

```
PYTHONPATH=. uv run python $TMPDIR/dpr.py YYYY-MM-DD [--strategy NAME] [--trades]
```

It opens every database `mode=ro`, writes nothing, prints a `RO_AUDIT` list. A day with no fills prints `n/a` and exits 0. Netting rule and the read-only trades.db trick are reused from `signal_engine/analysis/pages_vs_fills.py` and `smi-strategy-performance-analyst/references/query-recipes.md` (`sepa.py`); the netting is re-implemented here on purpose so the recompute is independent of `pages_vs_fills`.

## What it prints

- `RECOMPUTE` table: per strategy, gross from raw fills (this script), the `pages_vs_fills` fills figure, the difference, and the pages ledger (`strategy_closed_trades`). Tolerance Rs 1.00. `RECOMPUTE MISMATCH` = BUG/EXECUTION item with both numbers. `page n/a` = the ledger has no rows for the strategy (check `pages_vs_fills`, BUG-054 pattern).
- Per strategy: runner signal rows (`shadow_events`, `n/a` when the strategy is not on the runner, for example ORB), dispatched entries, declines, TIMEOUT rows; legs closed, wins/losses/flat, gross, estimated charges, net; best, worst, average win and loss; R (matched signal stops only: `n=x/y`); entry slippage bps vs signal price (positive = worse); long/short legs; exit-type mix from `trades.db` EXIT rows and the exit order kind (`STOP-ORDER`, `TAGGED-MARKET`, `UNTAGGED-TIME/SQUAREOFF`); entry-hour buckets (IST); per-symbol P&L; declines grouped (numbers replaced by `#`); gate skips grouped; sandbox order status counts; `risk_counters` use against the global `risk:` limits (flag at 80% or more); with `--trades` one line per closed leg.
- `ACCOUNT` line: gross, estimated charges, net, positions still open from fills. Run the script for each earlier session day to get week-to-date and the last-5-session average (a day with no fills prints `n/a`; do not average it as 0).

## Notes

- A "leg" is one closing fill (a partial exit is a separate leg), as in the ledger. A position closed in two legs shows two rows.
- Charges: `services.strategy_trade_enrichment.estimate_trade_costs` / the schedule `pages_vs_fills` uses for its "Estimated charges" block. The script feeds it legs rebuilt from fills, so when the ledger is missing rows (BUG-054) its charges can exceed the `pages_vs_fills` block, which prices only the ledger rows. State which basis you quote. The broker label comes from the ledger rows of the day, else `unknown`.
- Slippage and R use `enrich_trades` (signal matched on strategy, symbol, direction, date, entry price). Unmatched trades are excluded and counted in `n=`.
- Exit-type mix comes from `trades.db` EXIT context `exit_types`; the exit order kind comes from the closing fill's `sandbox_orders.price_type` (`SL...` = stop order) or an untagged strategy (time exit or square-off).
- Risk lines use the global `risk:` block; a per-strategy override in `strategy_profiles` is not read (check it by hand; for example `max_trades_per_day` differs per profile).
- `risk_counters.daily_loss` is gross losses; `daily_net_pnl` is an engine record, not the P&L.
- Unverified: none. All lines ran against 2026-12-02 and 2026-11-30 (week-to-date use) and a no-fills day (2026-12-05 prints `n/a`).

```python
"""Daily paper review - read-only per-day data script (one IST day, every sandbox strategy).

Usage (repo root):  PYTHONPATH=. uv run python $TMPDIR/dpr.py DAY [--strategy NAME] [--trades]
Writes nothing. Every database is opened file:<path>?mode=ro. Ends with RO_AUDIT.
Independent recompute: round trips are rebuilt here from raw sandbox_trades fills (average-cost
netting per strategy+symbol+product, untagged fills close whichever strategy holds the symbol),
NOT by calling pages_vs_fills.realised_from_fills. Charges use the same estimator as pages_vs_fills
(services.strategy_trade_enrichment.summarize_costs). Netting and ro() pattern: attribution to
pages_vs_fills.py and smi-strategy-performance-analyst/references/query-recipes.md (sepa.py).
"""
import argparse, json, re, sqlite3, sys
from collections import Counter, defaultdict
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("day")
ap.add_argument("--strategy", default=None)
ap.add_argument("--trades", action="store_true", help="print the trade list per strategy")
args = ap.parse_args()
DAY = args.day
TOL_INR = 1.0            # same dust tolerance as pages_vs_fills.TOLERANCE; larger = mismatch
NA = "n/a"
RO_AUDIT = []


def ro(path):
    uri = f"file:{path}?mode=ro"
    RO_AUDIT.append(uri)
    c = sqlite3.connect(uri, uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    return c


# Make the enrichment helper open trades.db read-only too (process-local; no repo change).
import services.strategy_trade_enrichment as ste
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


def _ro_engine_for(path):
    key = Path(path).resolve()
    RO_AUDIT.append(f"sqlalchemy:file:{key}?mode=ro")
    return create_engine(f"sqlite:///file:{key}?mode=ro&uri=true", poolclass=NullPool)


ste._engine_for = _ro_engine_for
from services.strategy_trade_enrichment import enrich_trades, summarize_costs

sbx = ro("db/sandbox.db"); trd = ro("signal_engine/data/trades.db")
rst = ro("signal_engine/data/runner_state.db"); led = ro("db/openalgo.db"); rsk = ro("signal_engine/data/risk.db")

# ---- 1. raw fills -> round trips (independent of pages_vs_fills)
fills = [dict(r) for r in sbx.execute(
    "select t.orderid, t.strategy, t.symbol, t.exchange, t.product, t.action, t.quantity q, t.price p, "
    "t.trade_timestamp ts, o.price_type pt from sandbox_trades t left join sandbox_orders o on o.orderid=t.orderid "
    "where date(t.trade_timestamp)=? order by t.trade_timestamp, t.id", (DAY,))]
if not fills:
    print(f"no sandbox fills on {DAY}: {NA} (no trade, or engine down; check the engine log). Nothing is filled with 0.")
    sys.exit(0)
UNTAGGED = {"", "AUTO_SQUARE_OFF"}
pos, cost, opened, nfill = defaultdict(float), defaultdict(float), {}, Counter()
legs = []


def apply(k, f, qty, kind):
    sign = 1 if f["action"].upper() == "BUY" else -1
    if pos[k] == 0 or (pos[k] > 0) == (sign > 0):
        tot = abs(pos[k]) + qty
        cost[k] = (cost[k] * abs(pos[k]) + f["p"] * qty) / tot
        if pos[k] == 0:
            opened[k] = f["ts"]
        pos[k] += sign * qty
        return
    closed = min(qty, abs(pos[k]))
    d = 1 if pos[k] > 0 else -1
    legs.append(dict(strategy=k[0], symbol=k[1], product=k[2], exchange=f["exchange"], mode="analyze",
                     direction="LONG" if d > 0 else "SHORT", closed_quantity=closed,
                     entry_price=round(cost[k], 4), exit_price=f["p"], realized_pnl=(f["p"] - cost[k]) * closed * d,
                     trade_date=DAY, closed_at=f["ts"], opened_at=opened.get(k), exit_kind=kind))
    pos[k] += sign * closed
    if qty - closed > 1e-9:
        pos[k] = sign * (qty - closed); cost[k] = f["p"]; opened[k] = f["ts"]


for f in fills:
    f["p"], f["q"] = float(f["p"]), float(f["q"])
    kind = ("STOP-ORDER" if (f["pt"] or "").startswith("SL") else
            "UNTAGGED-TIME/SQUAREOFF" if (f["strategy"] or "") in UNTAGGED else "TAGGED-MARKET")
    if (f["strategy"] or "") not in UNTAGGED:
        apply((f["strategy"], f["symbol"], f["product"] or "MIS"), f, f["q"], kind); continue
    sign = 1 if f["action"].upper() == "BUY" else -1
    left = f["q"]
    for k in [k for k, q in list(pos.items()) if k[1] == f["symbol"] and k[2] == (f["product"] or "MIS") and q * sign < 0]:
        take = min(left, abs(pos[k])); apply(k, f, take, kind); left -= take
    if left > 1e-9:
        print(f"NOTE untagged {f['action']} {left:g} {f['symbol']} closed nothing a strategy held (unattributed)")

# broker for the charge estimator: the ledger's value for the day, else n/a (never guessed)
bk = Counter(r[0] for r in led.execute("select broker from strategy_closed_trades where trade_date=? and mode='analyze'", (DAY,)))
broker = bk.most_common(1)[0][0] if bk else None
for lg in legs:
    lg["broker"] = broker or "unknown"
by = defaultdict(list)
for lg in legs:
    by[lg["strategy"]].append(lg)

# ---- 2. compare with pages_vs_fills (fills column) and with the pages (ledger)
try:
    from signal_engine.analysis import pages_vs_fills as pvf
    pvs = defaultdict(float)
    for k, v in pvf.realised_from_fills(pvf.load_fills_analyze(DAY)).items():
        pvs[k[0]] += v.realised
except Exception as ex:
    pvs = None; print("pages_vs_fills import failed:", type(ex).__name__, "- compare by hand")
page = defaultdict(float)
for r in led.execute("select strategy, sum(realized_pnl) s from strategy_closed_trades where trade_date=? and mode='analyze' group by 1", (DAY,)):
    page[r["strategy"]] = r["s"]
print(f"=== {DAY} RECOMPUTE: raw fills {len(fills)}, round-trip legs {len(legs)}, broker for charges: {broker or 'n/a'}")
print(f"{'strategy':22}{'mine':>10}{'pvf fills':>11}{'diff':>8}{'page':>10}  verdict (tolerance Rs {TOL_INR:g})")
for s in sorted(by):
    mine = sum(x["realized_pnl"] for x in by[s])
    p = pvs.get(s) if pvs is not None else None
    d = None if p is None else mine - p
    v = NA if d is None else ("OK" if abs(d) <= TOL_INR else "RECOMPUTE MISMATCH")
    pg = page.get(s)
    pgs = f"{pg:10.1f}" if s in page else f"{'n/a':>10}"
    print(f"{s:22}{mine:10.1f}{(p if p is not None else float('nan')):11.1f}{(d if d is not None else float('nan')):8.1f}{pgs}  {v}"
          + ("" if s in page and abs(page[s] - mine) <= TOL_INR else "  | page differs from fills (see pages_vs_fills)"))

# ---- 3. signals, declines, skips, exits (trades.db / runner_state.db)
sig = [dict(r) for r in trd.execute(
    "select strategy,direction,status,message,symbol,context from trades where trade_mode='analyze' "
    "and substr(coalesce(executed_at,received_at),1,10)=?", (DAY,))]
skips = defaultdict(Counter); nsig = Counter()
for r in rst.execute("select strategy,kind,reason from shadow_events where day=?", (DAY,)):
    if r["kind"] == "signal":
        nsig[r["strategy"]] += 1
    elif r["kind"] == "skip":
        skips[r["strategy"]][re.sub(r"[\d.]+", "#", r["reason"] or "?")[:70]] += 1
orders = defaultdict(Counter)
for r in sbx.execute("select strategy,order_status,count(*) n from sandbox_orders where date(order_timestamp)=? group by 1,2", (DAY,)):
    orders[r["strategy"] or "(untagged)"][r["order_status"]] = r["n"]

# ---- 4. risk usage vs config
try:
    import yaml
    rk = yaml.safe_load(open("signal_engine/config.yaml", encoding="utf-8")).get("risk", {})
except Exception as ex:
    rk = {}; print("config risk: n/a", type(ex).__name__)
risk = {r["strategy"]: dict(r) for r in rsk.execute("select * from risk_counters where trade_date=? and mode='analyze'", (DAY,))}

# ---- 5. per-strategy report
acc = dict(g=0.0, c=0.0, n=0.0)
for s in sorted(by):
    if args.strategy and s != args.strategy:
        continue
    L = sorted(by[s], key=lambda x: x["closed_at"])
    cs = ste.estimate_trade_costs(L)
    enr = enrich_trades(L, DAY, DAY)
    charges = None if any(c is None for c in cs) else sum(cs)
    gross = sum(x["realized_pnl"] for x in L)
    pn = [x["realized_pnl"] for x in L]
    w, l = [p for p in pn if p > 0], [p for p in pn if p < 0]
    net = None if charges is None else gross - charges
    acc["g"] += gross
    if charges is not None:
        acc["c"] += charges; acc["n"] += net
    ex = Counter()
    for r in sig:
        if r["strategy"] == s and r["direction"] == "EXIT" and r["status"] == "SUCCESS":
            try:
                ex["+".join(json.loads(r["context"]).get("exit_types", ["?"]))] += 1
            except Exception:
                ex["?"] += 1
    ent = [r for r in sig if r["strategy"] == s and r["direction"] in ("LONG", "SHORT")]
    dec = Counter(re.sub(r"[\d.]+", "#", (r["message"] or "")[:90]) for r in ent if r["status"] == "DECLINED")
    rs = [e["r_multiple"] for e in enr if e.get("r_multiple") is not None]
    sl = [(e["entry_slippage"], float(e["entry_price"]) * float(e["closed_quantity"])) for e in enr if e.get("entry_slippage") is not None]
    sym, hr = defaultdict(float), defaultdict(lambda: [0, 0.0])
    for x in L:
        sym[x["symbol"]] += x["realized_pnl"]
        h = (x["opened_at"] or "")[11:13] or "?"
        hr[h][0] += 1; hr[h][1] += x["realized_pnl"]
    bw = max(L, key=lambda x: x["realized_pnl"]); ww = min(L, key=lambda x: x["realized_pnl"])
    print(f"\n--- {s}")
    print(f" runner signal rows {nsig.get(s, 'n/a') if s in nsig else 'n/a (none on the runner)'} | entries dispatched(SUCCESS) {sum(1 for r in ent if r['status']=='SUCCESS')} | declined {sum(dec.values())} | "
          f"TIMEOUT rows {sum(1 for r in sig if r['strategy']==s and r['status']=='TIMEOUT')}")
    print(f" legs closed {len(L)} (win {len(w)} / loss {len(l)} / flat {len(pn)-len(w)-len(l)}) | gross {gross:.1f} | est charges "
          f"{('n/a' if charges is None else format(charges, '.1f'))} | net {('n/a' if net is None else format(net, '.1f'))}")
    print(f" best {bw['symbol']} {bw['realized_pnl']:.1f} | worst {ww['symbol']} {ww['realized_pnl']:.1f} | avg win {(round(sum(w)/len(w),1)) if w else NA} | avg loss {(round(sum(l)/len(l),1)) if l else NA}")
    print(f" R: n={len(rs)}/{len(L)} matched; mean {(round(sum(rs)/len(rs),2) if rs else NA)}; best {(round(max(rs),2) if rs else NA)}; worst {(round(min(rs),2) if rs else NA)}")
    print(f" entry slippage bps vs signal price (+ = worse): {(round(1e4*sum(a for a,_ in sl)/sum(b for _,b in sl),2) if sl else NA)} (n={len(sl)})")
    print(f" long/short legs: {dict(Counter(x['direction'] for x in L))} | exit types (trades.db EXIT): {dict(ex) or NA} | exit orders: {dict(Counter(x['exit_kind'] for x in L))}")
    print(f" entry-hour IST (legs, pnl): { {h: (n, round(p)) for h, (n, p) in sorted(hr.items())} }")
    print(f" per-symbol pnl: { {k: round(v) for k, v in sorted(sym.items(), key=lambda kv: kv[1])} }")
    print(f" declines: {dict(dec) or 'none'}")
    print(f" skips before dispatch (shadow_events): {dict(skips[s].most_common(4)) or 'none'}")
    print(f" sandbox orders: {dict(orders.get(s, {}))}")
    rc = risk.get(s)
    if rc:
        cap = rc.get("day_start_capital") or 0
        used = rc["daily_loss"] / (cap * rk["daily_loss_limit"]) * 100 if cap and rk.get("daily_loss_limit") else None
        print(f" risk.db: trades_today {rc['trades_today']} (global limit {rk.get('max_trades_per_day', NA)}; a strategy override in strategy_profiles may differ), daily_loss {rc['daily_loss']:.1f} = "
              f"{('n/a' if used is None else format(used, '.0f'))}% of daily_loss_limit {rk.get('daily_loss_limit', NA)} x capital {cap:.0f}"
              f"{'  <-- AT/WITHIN 20% OF LIMIT' if used is not None and used >= 80 else ''}; open_positions {rc['open_positions']}")
    else:
        print(" risk.db: n/a (no row)")
    if args.trades:
        for x, e in zip(L, enr):
            sb = e.get("entry_slippage")
            print(f"   {x['opened_at'][11:19] if x['opened_at'] else '?'} -> {x['closed_at'][11:19]} {x['symbol']:12}{x['direction']:6}qty {x['closed_quantity']:g} "
                  f"in {x['entry_price']:.2f} out {x['exit_price']:.2f} pnl {x['realized_pnl']:.1f} R {e.get('r_multiple')} "
                  f"slip_bps {(round(1e4*sb/(float(x['entry_price'])*float(x['closed_quantity'])),1) if sb is not None else NA)} exit {x['exit_kind']}")
open_pos = {k: q for k, q in pos.items() if abs(q) > 1e-9}
print(f"\nACCOUNT (strategies shown): gross {acc['g']:.1f} | est charges {acc['c']:.1f} | net {acc['n']:.1f} | still open at end of fills: {open_pos or 'none'}")
print("\nRO_AUDIT:"); [print(" ", u) for u in sorted(set(RO_AUDIT))]
assert all("mode=ro" in u for u in RO_AUDIT)
```
