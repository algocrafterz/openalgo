"""Unresolved 'unconfirmed' BreakingTrade orders (entries and exits): the close-day and open-day check.

An order ends 'unconfirmed' when the engine may have sent it but cannot prove it (see
signal_engine/intake/ingest_outbox.py). The engine never sends it again, so only a person can finish it:
check the broker, close the position by hand if it is open, then record that with
`--resolve`. This module only reads. Unresolved means engine_status = 'unconfirmed' and
engine_resolved_at empty, at any age: an old row stays on the list until it is resolved.
"""

from __future__ import annotations

import os
import shlex

from signal_engine.intake import ingest_outbox
from signal_engine.ops import model
from signal_engine.ops.model import FAIL, OK, Check
from utils.logging import get_logger

logger = get_logger(__name__)

CHECK_NAME = "unconfirmed exits"
_HELD = ingest_outbox.TRACKED_MARKER

RESOLVE_HELP = (
    "PYTHONPATH=. uv run python -m signal_engine.intake.ingest_outbox "
    '--resolve <row> --symbol <symbol> --note "<what you found>"'
)
UNREADABLE = (
    "The check could not read the outbox, so unconfirmed orders (entries and exits) cannot be "
    "ruled out. "
    "Check the broker positions for the BreakingTrade strategies by hand."
)
SQUARE_OFF_WARNING = (
    "MIS auto-square-off at the close is not proof that the exit was resolved: it may have "
    "closed the position for another reason, so the row stays on this list until you resolve it."
)


def _split_note(note: str | None) -> tuple[str, str]:
    """(reason, tracked position) from the engine note. Older rows carry no position."""
    text = note or ""
    reason, sep, held = text.partition(_HELD)
    return reason.strip() or "not recorded", held.strip() if sep else "not recorded"


def rows(path: str | None = None) -> list[dict] | None:
    """The unresolved rows, shaped for display. None when there is no database yet."""
    found = ingest_outbox.fetch_unconfirmed(path)
    if found is None:
        return None
    shaped = []
    for r in found:
        reason, held = _split_note(r.get("engine_note"))
        full = ingest_outbox._describe(r["message"])[1]
        shaped.append(
            {
                "id": r["id"],
                "strategy": r["strategy"] or "-",
                "symbol": r["symbol"] or "-",
                "held": held,
                "sig_id": r.get("engine_sig_id") or "-",
                "level": ingest_outbox._tp_level(r["message"]) or "-",
                "kind": r["kind"],
                "attempts": r.get("engine_attempts") or 1,
                "reason": reason,
                # An interrupted ENTRY (a BUY or SELL that may have been sent) is listed too.
                "entry": r["kind"] in ingest_outbox.SIGNAL_KINDS,
                "partial": not full and r["kind"] not in ingest_outbox.SIGNAL_KINDS,
                "created": r["created_at"],
                "claimed": r.get("engine_claimed_at") or "-",
            }
        )
    return shaped


def instruction(r: dict) -> str:
    if r["symbol"] in ("", "-"):
        command = RESOLVE_HELP.replace("<row>", str(r["id"])).replace(
            "<symbol>", "<the symbol you checked>"
        )
        return (
            f"This row has no recorded symbol. Check the broker positions for {r['strategy']} "
            "and close by hand any that are still open. Then resolve the row with the symbol "
            f"of the position you checked, and add --confirm-no-symbol: {command} "
            "--confirm-no-symbol"
        )
    command = RESOLVE_HELP.replace("<row>", shlex.quote(str(r["id"]))).replace(
        "<symbol>", shlex.quote(r["symbol"])
    )
    if r.get("entry"):
        return (
            f"Check the broker position for {r['strategy']} {r['symbol']}. The entry order may "
            "have been sent and filled with no stop placed. If a position is open and you do "
            f"not want it, close it by hand. Then resolve the row: {command}"
        )
    return (
        f"Check the broker position for {r['strategy']} {r['symbol']}. If it is still open, "
        f"close it by hand. Then resolve the row: {command}"
    )


def headline(found: list[dict]) -> str:
    n = len(found)
    entries = sum(1 for r in found if r.get("entry"))
    if entries:
        exits = n - entries
        what = f"{entries} entr{'ies' if entries != 1 else 'y'}"
        if exits:
            what = f"{exits} exit{'s' if exits != 1 else ''} and {what}"
        verb = "bought" if not exits else "sold or bought"
        return (
            f"ACTION REQUIRED: {what} not confirmed. The engine may or may not have {verb}, "
            "and it will not try again. Check the broker for each position listed below. "
            + SQUARE_OFF_WARNING
        )
    partial = sum(1 for r in found if r["partial"])
    extra = f" ({partial} partial)" if partial else ""
    return (
        f"ACTION REQUIRED: {n} exit{'s' if n != 1 else ''} not confirmed{extra}. The engine "
        "may or may not have sold, and it will not try again. Check the broker for each "
        "position listed below. " + SQUARE_OFF_WARNING
    )


def _state(path: str | None) -> str | None:
    """Why a readable outbox cannot hold unconfirmed orders yet, or None when it can."""

    def work(conn):
        have = ingest_outbox._columns(conn)
        if not have:
            return "outbox not migrated yet (no outbox table), so no unresolved orders"
        if "engine_status" not in have:
            return "outbox not migrated yet (no engine_status column), so no unresolved orders"
        return None

    return ingest_outbox._retrying(work, path or ingest_outbox.DB_PATH, read_only=True)


def check(path: str | None = None) -> tuple[Check, list[dict]]:
    """The check for the ops phases and the rows behind it. Never raises, never writes."""
    try:
        found = rows(path)
        state = None if found is None else _state(path)
    except Exception:
        logger.exception("The unconfirmed-order list could not be read")
        return Check(CHECK_NAME, FAIL, UNREADABLE), []
    if found is None:
        return Check(CHECK_NAME, OK, "no outbox database found, so no unresolved orders"), []
    if state:
        return Check(CHECK_NAME, OK, state), []
    if not found:
        return Check(CHECK_NAME, OK, "no unresolved unconfirmed orders (entries and exits)"), []
    parts = [
        f"row {r['id']} {r['strategy']} {r['symbol']} {r['level']}"
        f"{' PARTIAL' if r['partial'] else ''}{' ENTRY' if r.get('entry') else ''} "
        f"tracked={r['held']} sig_id={r['sig_id']} "
        f"attempts={r['attempts']} created={r['created']}"
        for r in found
    ]
    return (
        Check(
            CHECK_NAME,
            FAIL,
            f"ACTION REQUIRED, {len(found)} unresolved: " + "; ".join(parts),
        ),
        found,
    )


def render(found: list[dict], day: str, evidence: str | None = None) -> str:
    """The dedicated report. The first line is the headline; one block per row."""
    if not found:
        return (
            f"# Unconfirmed orders (entries and exits), {day}: none unresolved\n\n"
            + (f"{evidence}.\n\n" if evidence else "")
            + "Every order the engine could not confirm has been resolved by an operator, or "
            "there were none.\n"
        )
    out = [
        f"# ACTION REQUIRED, {day}: {len(found)} unconfirmed "
        + ("order(s)" if any(r.get("entry") for r in found) else "exit(s)"),
        "",
        headline(found),
        "",
    ]
    for r in found:
        kind = "ENTRY" if r.get("entry") else "PARTIAL EXIT" if r["partial"] else "full exit"
        out += [
            f"## Row {r['id']}: {r['strategy']} {r['symbol']} ({kind})",
            "",
            f"- Strategy: {r['strategy']}",
            f"- Symbol: {r['symbol']}",
            f"- Tracked position when it was recorded: {r['held']}",
            f"- Signal id: {r['sig_id']}",
            f"- Level: {r['level']}",
            f"- Kind: {r['kind']}",
            f"- Row id: {r['id']}",
            f"- Attempts: {r['attempts']}",
            f"- Reason: {r['reason']}",
            f"- Created: {r['created']}",
            f"- Claimed: {r['claimed']}",
            f"- What to do: {instruction(r)}",
            "",
        ]
    return "\n".join(out)


def run(day: str, path: str | None = None, folder: str | None = None) -> list[dict]:
    """Read the unresolved rows, write reports/unconfirmed-exits-<day>.md, return the rows."""
    result, found = check(path)
    write_report(day, result, found, folder)
    return found


def report_text(day: str, result: Check, found: list[dict]) -> str:
    if result.status == FAIL and not found:
        return f"# ACTION REQUIRED, {day}: unconfirmed orders (entries and exits) NOT CHECKED\n\n{UNREADABLE}\n"
    return render(found, day, result.evidence)


def write_report(day: str, result: Check, found: list[dict], folder: str | None = None) -> None:
    """Write reports/unconfirmed-exits-<day>.md from a check already made."""
    folder = folder or model.REPORTS  # at call time, so a patched model.REPORTS is honoured
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"unconfirmed-exits-{day}.md"), "w", encoding="utf-8") as fh:
        fh.write(report_text(day, result, found))
