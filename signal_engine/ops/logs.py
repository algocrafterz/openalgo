"""Reading the platform's logs for one IST day: shared by preflight, liveness and the log scan."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SE_LOGS = os.path.join(REPO, "signal_engine", "logs")
APP_ERRORS = os.path.join(REPO, "log", "errors.jsonl")

#: Numbers, order ids, prices and hex ids vary per occurrence; the signature is the rest.
_VARIABLE = re.compile(r"0x[0-9a-f]+|\d+(?:[.:]\d+)*")

#: The engine/, common/ and intake/ packages used to be top-level modules (signal_engine.executor).
#: Their loggers are now signal_engine.engine.executor and so on; the old name stays the signature
#: so a fingerprint seen before the move still matches the same error after it.
_MOVED_LOGGER = re.compile(r"^signal_engine\.(?:engine|common|intake)\.")


def signature(logger_name: str, message: str, symbol: str = "") -> str:
    """One line per kind of error: the logger plus the message with its variable parts masked.

    The record's symbol is masked too, or a timeout on KAYNES and one on JSWENERGY read as two
    different errors.
    """
    logger_name = _MOVED_LOGGER.sub("signal_engine.", logger_name)
    first = (message or "").strip().splitlines()[0] if message else ""
    if symbol and symbol != "-":
        first = re.sub(rf"(?<![A-Z0-9]){re.escape(symbol)}(?![A-Z0-9])", "<SYM>", first)
    return f"{logger_name}: {_VARIABLE.sub('#', first)[:140]}"


def engine_log(day: str) -> str:
    return os.path.join(SE_LOGS, f"signal_engine_analyze_{day}.log")


def engine_lines(day: str, start: str = "00:00", end: str = "23:59") -> list[str]:
    """Lines of the day's engine log whose HH:MM is within [start, end]."""
    path = engine_log(day)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", errors="replace") as handle:
        return [line for line in handle if line[:10] == day and start <= line[11:16] <= end]


def _records(path: str) -> Iterator[dict]:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def engine_errors(day: str) -> Iterator[tuple[str, str, str, str]]:
    """(HH:MM:SS, logger, message, symbol) for each record in signal_engine/logs/errors_<day>.jsonl.

    One JSON object per line: time (ISO, +05:30), level, logger, module, message, ...
    """
    for record in _records(os.path.join(SE_LOGS, f"errors_{day}.jsonl")):
        stamp = str(record.get("time", ""))
        if stamp[:10] == day:
            yield (
                stamp[11:19],
                str(record.get("logger", "signal_engine")),
                str(record.get("message", "")),
                str(record.get("symbol", "")),
            )


def app_errors(day: str) -> Iterator[tuple[str, str, str, str]]:
    """(HH:MM:SS, logger, message, "") for the day's records in OpenAlgo's log/errors.jsonl.

    One JSON object per line: ts ("YYYY-MM-DD HH:MM:SS", IST), level, logger, module, file, message.
    """
    for record in _records(APP_ERRORS):
        stamp = str(record.get("ts", ""))
        if stamp[:10] == day:
            yield (
                stamp[11:19],
                str(record.get("logger", "openalgo")),
                str(record.get("message", "")),
                "",
            )


_SUMMARY = "EOD DAY SUMMARY"
_FIELD = re.compile(r"(\w+)=(\S+)")


def eod_verdict(day: str, *, is_trading_day=None) -> str:
    """One line: the EOD pass verdict for `day`, from the 14:40-15:00 engine log and the errors.

    Reads only; sends and changes nothing. `is_trading_day` defaults to the calendar the
    close-day and phase scripts use (weekday and not an NSE holiday).
    """
    if is_trading_day is None:
        from signal_engine.ops import automation  # lazy: automation imports this module

        is_trading_day = automation.is_trading_day

    def line(operational: str, exit_: str, held: int | str, detail: str) -> str:
        return f"EOD VERDICT {day} operational={operational} exit={exit_} held={held} detail={detail}"

    try:
        if not is_trading_day(day):
            return line("SKIPPED", "SKIPPED", 0, "weekend or NSE holiday")
        lines = engine_lines(day, "14:40", "15:00")
        error_seen = any("TIME EXIT ERROR" in ln for ln in lines) or any(
            "TIME EXIT ERROR" in message for _t, _l, message, _s in engine_errors(day)
        )
    except Exception as exc:  # noqa: BLE001 - a verdict line must always come out
        return line("FAIL", "UNKNOWN", "unknown", f"verdict could not be read ({type(exc).__name__})")
    summaries = [ln for ln in lines if _SUMMARY in ln]
    if not summaries:
        detail = "no EOD DAY SUMMARY (missed pass)" + ("; TIME EXIT ERROR logged" if error_seen else "")
        return line("FAIL", "UNKNOWN", "unknown", detail)
    fields = dict(_FIELD.findall(summaries[-1].split(_SUMMARY, 1)[1]))
    operational = fields.get("operational", "")
    exit_ = fields.get("exit", "")
    held = fields.get("held", "")
    if operational not in ("PASS", "FAIL") or exit_ not in ("PASS", "NOT_TESTED", "UNRESOLVED") or not held.isdigit():
        return line("FAIL", "UNKNOWN", "unknown", "unreadable EOD DAY SUMMARY")
    parts = [f"eligible={fields.get('eligible', '?')}", f"closed={fields.get('closed', '?')}"]
    if "failure" in fields:
        parts.append(f"failure={fields['failure']}")
    if error_seen:
        operational = "FAIL"
        parts.append("TIME EXIT ERROR logged")
    return line(operational, exit_, held, " ".join(parts))
