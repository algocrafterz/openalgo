"""Daily old-versus-new reconciliation report (services/fill_accounting_diff.py).

uv run pytest test/test_fill_accounting_diff.py -q
"""

import json
import sqlite3

import pytest
from fill_accounting_fixtures import at, paper_db
from test_fill_accounting_compare_old import _old_db

from services import fill_accounting as fa
from services import fill_accounting_diff as diff

# One tagged round trip for A and a tagged entry for B on 2026-12-01 (see fixtures: day 0).
FILLS = [
    ("a1", "A", "INFY", "BUY", 2, 50, at(0)),
    ("a2", "A", "INFY", "SELL", 2, 60, at(5)),
    ("b1", "B", "TCS", "BUY", 1, 100, at(1)),
    ("b2", "B", "TCS", "SELL", 1, 110, at(6)),
]


def _setup(tmp_path, old_rows):
    fills_db = paper_db(tmp_path / "sandbox.db", FILLS)
    old_db = _old_db(tmp_path / "openalgo.db", old_rows)
    return fills_db, old_db


def _run(tmp_path, fills_db, old_db, *extra):
    out_dir = tmp_path / "out"
    code = diff.main(
        [
            "--db", fills_db, "--old-db", old_db, "--out-dir", str(out_dir),
            "--run-date", "2026-12-05", "--since", "2020-01-01", *extra,
        ]
    )  # fmt: skip
    return code, out_dir / "2026-12-05-analyze.json"


def test_matching_books_have_no_differences_and_gate_fails_on_too_few_sessions(tmp_path, capsys):
    fills_db, old_db = _setup(
        tmp_path,
        [("A", "INFY", "analyze", 20.0, "2026-12-01"), ("B", "TCS", "analyze", 10.0, "2026-12-01")],
    )
    code, path = _run(tmp_path, fills_db, old_db)
    out = capsys.readouterr().out
    assert code == diff.EXIT_TOO_FEW_SESSIONS == 4  # zero unexplained, 1 session of 10
    report = json.loads(path.read_text())
    assert report["summary"]["differing"] == 0 and report["summary"]["unexplained"] == 0
    assert report["gate"]["passed"] is False
    assert report["gate"]["fail_reason"] == "too few sessions compared"
    assert "RETIREMENT GATE: FAIL" in out and "sessions compared 1 of 10" in out


def test_a_named_cause_is_explained_and_exits_zero(tmp_path):
    # The old book has a row for C on a session with no fills at all: ledger_row_no_fill.
    fills_db, old_db = _setup(
        tmp_path,
        [
            ("A", "INFY", "analyze", 20.0, "2026-12-01"),
            ("B", "TCS", "analyze", 10.0, "2026-12-01"),
            ("C", "WIPRO", "analyze", 7.0, "2026-12-01"),
        ],
    )
    code, path = _run(tmp_path, fills_db, old_db)
    report = json.loads(path.read_text())
    (entry,) = report["differences"]
    assert entry["strategy"] == "C" and entry["classification"] == "explained"
    assert entry["reasons"] == ["ledger_row_no_fill"]
    assert report["summary"]["unexplained"] == 0
    assert code == diff.EXIT_TOO_FEW_SESSIONS  # explained only; the gate still needs 10 sessions


def test_an_unexplained_difference_exits_non_zero_and_fails_the_gate(tmp_path, capsys):
    fills_db, old_db = _setup(
        tmp_path,
        [("A", "INFY", "analyze", 20.0, "2026-12-01"), ("B", "TCS", "analyze", 10.0, "2026-12-01")],
    )
    con = sqlite3.connect(old_db)
    con.execute(
        "UPDATE strategy_closed_trades SET realized_pnl = realized_pnl + 25 WHERE strategy = 'A'"
    )
    con.commit()
    con.close()
    code, path = _run(tmp_path, fills_db, old_db)
    report = json.loads(path.read_text())
    (entry,) = report["differences"]
    assert entry["strategy"] == "A" and entry["difference"] == 25.0
    assert entry["classification"] == "unexplained"
    assert code == diff.EXIT_UNEXPLAINED == 3
    assert report["summary"]["unexplained"] == 1
    assert report["gate"]["passed"] is False
    # unexplained differences take precedence over the too-few-sessions exit (1 session here)
    assert report["gate"]["fail_reason"] == "unexplained differences"
    assert "RETIREMENT GATE: FAIL - unexplained differences" in capsys.readouterr().out


@pytest.mark.parametrize(
    "sessions, unexplained, passed",
    [(10, 0, True), (9, 0, False), (10, 1, False), (48, 0, True), (48, 2, False)],
)
def test_gate_needs_10_sessions_and_zero_unexplained(sessions, unexplained, passed):
    g = diff.gate({"sessions_compared": sessions, "unexplained": unexplained})
    assert g["passed"] is passed
    assert g["line"].startswith("RETIREMENT GATE: " + ("PASS" if passed else "FAIL"))
    assert f"sessions compared {sessions} of 10" in g["line"]


def test_the_report_is_read_only_and_dated(tmp_path):
    fills_db, old_db = _setup(tmp_path, [("A", "INFY", "analyze", 20.0, "2026-12-01")])
    before = (open(fills_db, "rb").read(), open(old_db, "rb").read())
    _code, path = _run(tmp_path, fills_db, old_db)
    assert path.name == "2026-12-05-analyze.json" and path.exists()
    assert (open(fills_db, "rb").read(), open(old_db, "rb").read()) == before


def test_too_few_sessions_line_names_the_reason():
    g = diff.gate({"sessions_compared": 9, "unexplained": 0})
    assert g["fail_reason"] == "too few sessions compared"
    assert "FAIL - too few sessions compared" in g["line"]


def test_a_report_that_cannot_be_written_exits_two_without_a_traceback(tmp_path, capsys):
    fills_db, old_db = _setup(tmp_path, [("A", "INFY", "analyze", 20.0, "2026-12-01")])
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")  # the out dir path is a file, so mkdir fails
    code = diff.main(
        [
            "--db", fills_db, "--old-db", old_db, "--out-dir", str(blocker / "sub"),
            "--run-date", "2026-12-05", "--since", "2020-01-01",
        ]
    )  # fmt: skip
    cap = capsys.readouterr()
    assert code == 2
    assert "could not be built or saved" in cap.err
    assert "Traceback" not in cap.err and "Traceback" not in cap.out
