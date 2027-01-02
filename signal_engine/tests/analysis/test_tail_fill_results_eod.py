"""EOD hook for tail_decisions.fill_results: never raises, idempotent, wired after the backfill.

Temp DBs only (the tail suite's autouse `isolated` fixture redirects tail_decisions.db).
"""

import re
import sqlite3
from pathlib import Path

import signal_engine.tests.engine.test_breakingtrade_tail as _tail
from signal_engine.analysis.breakingtrade import tail_decisions
from signal_engine.tests.engine.test_breakingtrade_tail import TODAY

isolated = _tail.isolated
market = _tail.market

CLOSE_DAY = Path(tail_decisions.__file__).resolve().parents[1] / "close_day.sh"


def _bars_for_tcs():
    lo, _ = tail_decisions._day_epochs(TODAY)
    t = lambda h, m: lo + h * 3600 + m * 60  # noqa: E731
    return [(t(10, 16), 508, 503, 507), (t(10, 40), 521, 507, 520)]


def _first_touch():
    conn = sqlite3.connect(tail_decisions.db_path())
    try:
        return conn.execute("SELECT first_touch FROM tail_decisions").fetchone()[0]
    finally:
        conn.close()


class TestFillResultsSafe:
    def test_fills_and_is_idempotent(self):
        tail_decisions.record(TODAY, "TCS", "B", "buy", "queued", entry=505, sl=490, tp=520)
        src = lambda s, d: _bars_for_tcs()  # noqa: E731
        assert tail_decisions.fill_results_safe(TODAY, src) == 1
        assert _first_touch() == "TP1"
        assert tail_decisions.fill_results_safe(TODAY, src) == 0

    def test_bars_failure_never_raises(self):
        tail_decisions.record(TODAY, "TCS", "B", "buy", "queued", entry=505, sl=490, tp=520)

        def boom(symbol, day):
            raise RuntimeError("historify locked")

        assert tail_decisions.fill_results_safe(TODAY, boom) == 0
        assert _first_touch() is None

    def test_db_failure_never_raises(self, monkeypatch):
        monkeypatch.setattr(tail_decisions, "_connect", lambda *a: (_ for _ in ()).throw(OSError("x")))
        assert tail_decisions.fill_results_safe(TODAY, lambda s, d: []) is None

    def test_bad_day_never_raises(self):
        assert tail_decisions.fill_results_safe("not-a-day", lambda s, d: []) is None


class TestMain:
    def test_main_exits_zero_even_when_it_fails(self, monkeypatch, capsys):
        monkeypatch.setattr(tail_decisions, "_connect", lambda *a: (_ for _ in ()).throw(OSError("x")))
        assert tail_decisions.main([TODAY]) == 0
        assert "not filled" in capsys.readouterr().out

    def test_main_reports_count(self, monkeypatch, capsys):
        tail_decisions.record(TODAY, "TCS", "B", "buy", "queued", entry=505, sl=490, tp=520)
        monkeypatch.setattr(tail_decisions, "duckdb_bars", lambda s, d, p=None: _bars_for_tcs())
        assert tail_decisions.main([TODAY]) == 0
        assert "1 row" in capsys.readouterr().out

    def test_main_without_day_exits_zero(self, capsys):
        assert tail_decisions.main([]) == 0


class TestCloseDayWiring:
    def _text(self):
        return CLOSE_DAY.read_text()

    def test_runs_after_the_backfill_is_joined(self):
        text = self._text()
        joined = text.index('wait "$BACKFILL_PID"')
        hook = text.index("breakingtrade.tail_decisions")
        assert hook > joined

    def test_is_not_a_step_and_cannot_fail_the_close(self):
        text = self._text()
        line = next(l for l in text.splitlines() if "breakingtrade.tail_decisions" in l
                    and not l.lstrip().startswith("#"))
        assert not line.lstrip().startswith("step ")
        block = text[text.index("breakingtrade.tail_decisions") - 400: text.index("breakingtrade.tail_decisions") + 400]
        assert "timeout" in block and "||" in block

    def test_gated_on_a_successful_backfill(self):
        text = self._text()
        assert re.search(r'wait "\$BACKFILL_PID"\s*\n?\s*BACKFILL_RC=\$\?', text)
        assert '"$BACKFILL_RC" -eq 0' in text
