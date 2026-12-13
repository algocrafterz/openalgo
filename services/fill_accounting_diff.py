"""Daily old-versus-new reconciliation report (Phase 1, shadow, read-only).

Compares, per strategy and session, the OLD strategy book (``strategy_closed_trades``) with
the fill-derived numbers of ``services.fill_accounting``. Every difference is classified:

* explained: ``explain_old_differences`` names a cause for every symbol part and the parts
  add up to the difference (for example ``stale_leg_across_sessions``,
  ``untagged_square_off_not_booked``, ``overfill``, ``unresolved_fill``,
  ``ledger_row_no_fill``, ``pre_ledger_backfill``). A session the fills show as open at
  session end, a policy-allocated close and unknown charges are named in ``notes``.
* unexplained: any part with no named cause, or parts that do not sum to the difference.

``fills`` in the report gives the fill-derived gross, charges and net for the same filter,
computed by the same functions as the strategy pages (``fill_accounting.page_rows`` then
``strategy_trade_enrichment.summarize_costs``), so the report and the pages agree to the paisa.

Nothing is written to the accounting databases. The result file goes to
``reports/fill-accounting-diff/<date>-<mode>.json``.

Retirement gate: passes only when at least ``GATE_MIN_SESSIONS`` sessions were compared and
there are zero unexplained differences. Exit codes:

* 0: the gate passes.
* 2: the report could not be built or written.
* 3: at least one difference is unexplained (this wins over exit 4).
* 4: the gate fails only because fewer than ``GATE_MIN_SESSIONS`` sessions were compared
  (zero unexplained differences).

    uv run python -m services.fill_accounting_diff
    uv run python -m services.fill_accounting_diff --mode live --since 2026-09-25
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from services import fill_accounting as fa
from utils.logging import get_logger

logger = get_logger(__name__)

GATE_MIN_SESSIONS = 10
DEFAULT_OUT_DIR = Path("reports") / "fill-accounting-diff"
EXIT_UNEXPLAINED = 3
EXIT_TOO_FEW_SESSIONS = 4


def _notes(row: dict, rel: dict | None) -> list[str]:
    """Named facts from fill_accounting about this strategy-session, for the reader."""
    notes = []
    if rel:
        if rel.get("open_at_session_end"):
            notes.append("open_at_session_end")
        if rel.get("attribution_basis") == "rule-attributed-policy":
            notes.append("policy_allocation")
        if rel.get("unresolved_candidate"):
            notes.append("unresolved_candidate")
        if rel.get("account_missing_close"):
            notes.append("account_missing_close")
    if row.get("new_executions_complete") is False:
        notes.append("executions_incomplete")
    return notes


def build_report(
    d: dict,
    execs: list[dict],
    old_rows: list[dict],
    *,
    since: str | None = None,
    day: str | None = None,
    strategy: str | None = None,
    tol: float = 1.0,
) -> dict:
    """Pure comparison of one derivation against the old book rows."""

    def keep(r: dict) -> bool:
        return (
            (day is None or r["session"] == day)
            and (since is None or r["session"] >= since)
            and (strategy is None or r["strategy"] == strategy)
        )

    rel = {(r["strategy"], r["session"]): r for r in d["reliability"]}
    comparison = [r for r in fa.compare_old(d, old_rows) if keep(r)]
    diffs = [x for x in fa.explain_old_differences(d, execs, old_rows, tol) if keep(x)]
    entries = []
    for x in diffs:
        unexplained = x["status"] == "UNEXPLAINED"
        entries.append(
            {
                "session": x["session"],
                "strategy": x["strategy"],
                "old_gross": x["old_gross"],
                "new_gross": x["new_gross"],
                "difference": x["difference"],
                "classification": "unexplained" if unexplained else "explained",
                "reasons": sorted({p["cause"] for p in x["parts"]}),
                "notes": _notes(x, rel.get((x["strategy"], x["session"]))),
                "parts": x["parts"],
            }
        )
    sessions = sorted({r["session"] for r in comparison})
    unexplained = [e for e in entries if e["classification"] == "unexplained"]
    summary = {
        "strategy_sessions": len(comparison),
        "sessions_compared": len(sessions),
        "matching_within_tolerance": len(comparison) - len(entries),
        "differing": len(entries),
        "explained": len(entries) - len(unexplained),
        "unexplained": len(unexplained),
        "tolerance_rupees": tol,
        "old_gross": round(sum(r["old_gross"] for r in comparison), 2),
        "new_gross": round(sum(r["new_gross"] for r in comparison), 2),
    }
    return {
        "summary": summary,
        "gate": gate(summary),
        "fills": fill_totals(d, keep),
        "differences": entries,
    }


def fill_totals(d: dict, keep) -> dict:
    """Fill-derived gross, charges and net of the strategy legs `keep` selects (by session and
    strategy), on the same rows and functions as the strategy pages. Charges and net are None
    unless every leg has a known charge; the basis counts say why."""
    from services.strategy_trade_enrichment import summarize_costs  # lazy: imports DB modules

    rows = [
        r for r in fa.page_rows(d) if keep({"session": r["trade_date"], "strategy": r["strategy"]})
    ]
    costs = summarize_costs(rows)
    open_positions = [
        p
        for p in d["strategy"]["residuals"]
        if keep({"session": p["partition"], "strategy": p["account"].split("|", 1)[1]})
    ]
    return {
        "legs": len(rows),
        "quantity": sum(r["closed_quantity"] for r in rows),
        "gross": round(sum(r["realized_pnl"] for r in rows), 2),
        "charges": costs["est_costs"],
        "net": costs["net_after_costs"],
        "charges_basis": costs["charges_basis"],
        "charges_recorded_legs": costs["charges_recorded_legs"],
        "charges_estimated_legs": costs["charges_estimated_legs"],
        "charges_unknown_legs": costs["charges_unknown_legs"],
        "open_positions": len(open_positions),
    }


def gate(summary: dict) -> dict:
    """Retirement gate: at least GATE_MIN_SESSIONS sessions and zero unexplained."""
    sessions = summary["sessions_compared"]
    unexplained = summary["unexplained"]
    passed = sessions >= GATE_MIN_SESSIONS and unexplained == 0
    if passed:
        reason = None
    elif unexplained:
        reason = "unexplained differences"
    else:
        reason = "too few sessions compared"
    return {
        "passed": passed,
        "fail_reason": reason,
        "sessions_compared": sessions,
        "sessions_required": GATE_MIN_SESSIONS,
        "unexplained": unexplained,
        "line": (
            f"RETIREMENT GATE: {'PASS' if passed else 'FAIL'}"
            f"{'' if passed else ' - ' + reason} "
            f"(sessions compared {sessions} of {GATE_MIN_SESSIONS} required, "
            f"unexplained differences {unexplained})"
        ),
    }


def write_report(report: dict, out_dir: Path, run_date: str, mode: str) -> Path:
    """Write the dated result file. One file per run date and mode; a re-run replaces it."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{run_date}-{mode}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, default=str)
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.fill_accounting_diff")
    ap.add_argument("--mode", choices=("analyze", "live"), default="analyze")
    ap.add_argument("--since", default=fa.DEFAULT_EVALUATION_START)
    ap.add_argument("--day")
    ap.add_argument("--strategy")
    ap.add_argument("--charges", choices=fa.CHARGE_VIEWS, default="sandbox_recorded")
    ap.add_argument("--db", help="override the fills SQLite path (tests)")
    ap.add_argument("--old-db", help="override the openalgo.db path (tests)")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    ap.add_argument("--run-date", help="date in the result file name (default: today)")
    args = ap.parse_args(argv)
    try:
        execs = fa.load_paper(args.db) if args.mode == "analyze" else fa.load_live(args.db)
        d = fa.derive(execs, args.charges)
        old = fa.load_old_closed_trades(args.old_db, args.mode)
        report = build_report(d, execs, old, since=args.since, day=args.day, strategy=args.strategy)
        run_date = args.run_date or datetime.now().strftime("%Y-%m-%d")
        path = write_report(report, Path(args.out_dir), run_date, args.mode)
    except Exception:
        logger.exception("Fill accounting diff report failed")
        sys.stderr.write(
            "The reconciliation report could not be built or saved. See log/errors.jsonl.\n"
        )
        return 2
    s = report["summary"]
    f = report["fills"]
    sys.stdout.write(
        f"fill-accounting-diff {args.mode}: {s['strategy_sessions']} strategy-sessions, "
        f"{s['differing']} differ, {s['explained']} explained, {s['unexplained']} unexplained\n"
        f"fills ({args.charges}): {f['legs']} legs, gross {f['gross']}, charges {f['charges']}, "
        f"net {f['net']} (charges {f['charges_basis']}: {f['charges_recorded_legs']} recorded, "
        f"{f['charges_estimated_legs']} estimated, {f['charges_unknown_legs']} unknown)\n"
        f"result file: {path}\n{report['gate']['line']}\n"
    )
    if s["unexplained"]:
        return EXIT_UNEXPLAINED
    return 0 if report["gate"]["passed"] else EXIT_TOO_FEW_SESSIONS


if __name__ == "__main__":
    sys.exit(main())
