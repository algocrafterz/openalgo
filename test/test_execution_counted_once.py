"""No execution is counted in two ownership views (live): strategy, discretionary, unresolved.

Six-fill synthetic ledger: a tagged strategy entry, a MANUAL close of it (origin manual,
ownership strategy), a manual round trip (discretionary), an unresolved fill and a
broker/RMS system-marker fill.

    uv run pytest test/test_execution_counted_once.py -q
"""

from fill_accounting_fixtures import at, live_db

from services import fill_accounting as fa

FILLS = [
    ("o1", "strategy_tag", "S1", "SBIN", "BUY", 10, 100, at(0)),
    ("o2", "manual", None, "SBIN", "SELL", 10, 105, at(1)),
    ("o3", "manual", None, "INFY", "BUY", 5, 200, at(2)),
    ("o4", "ui_manual", None, "INFY", "SELL", 5, 210, at(3)),
    ("o5", "unresolved", None, "TCS", "BUY", 3, 3000, at(4)),
    ("o6", "unresolved", None, "TCS", "SELL", 3, 3010, at(5), {"sm": "RMS SQUARE OFF"}),
]


def _derive(tmp_path, fills=FILLS):
    execs = fa.load_live(live_db(tmp_path / "openalgo.db", fills))
    return execs, fa.derive(execs)


def test_each_execution_has_exactly_one_ownership(tmp_path):
    execs, d = _derive(tmp_path)
    by_order = {e["order_id"]: d["attributions"][e["exec_id"]] for e in execs}
    assert {o: (a["origin"], a["ownership"], a["reason"]) for o, a in by_order.items()} == {
        "o1": ("automated", "strategy:S1", "strategy_tag"),
        "o2": ("manual", "strategy:S1", "single_holder_close"),
        "o3": ("manual", "discretionary", "manual_evidence"),
        "o4": ("manual", "discretionary", "manual_ui"),
        "o5": ("unknown", "unresolved", "unresolved:ledger_unresolved"),
        "o6": ("system", "unresolved", "unresolved:system_marker"),
    }
    assert fa.check_invariants(execs, d) == []


def test_manual_close_of_strategy_position_never_reaches_discretionary(tmp_path):
    execs, d = _derive(tmp_path)
    disc_ids = {e["order_id"] for e in fa.discretionary_input(execs)}
    assert disc_ids == {"o3", "o4"}
    (sleg,) = d["strategy"]["trades"]
    assert (sleg["strategy"], sleg["realized_pnl"], sleg["exit_origin"]) == ("S1", 50.0, "manual")
    (dleg,) = d["discretionary"]["trades"]
    assert (dleg["symbol"], dleg["realized_pnl"]) == ("INFY", 50.0)
    strat_ids = {f["parent"] for f in d["inputs"]["strategy"]}
    disc_ids = {f["parent"] for f in d["inputs"]["discretionary"]}
    assert not strat_ids & disc_ids


def test_double_counting_is_detected(tmp_path):
    execs, d = _derive(tmp_path)
    leaked = dict(d["inputs"]["strategy"][1], account="ACC1|DISCRETIONARY")
    d["inputs"]["discretionary"].append(leaked)  # simulate the manual close leaking
    assert any(v.startswith("I1") for v in fa.check_invariants(execs, d))


def test_manual_fill_that_does_not_exactly_close_a_strategy_is_unresolved(tmp_path):
    execs, d = _derive(
        tmp_path,
        [
            ("o1", "strategy_tag", "S1", "SBIN", "BUY", 10, 100, at(0)),
            ("o2", "manual", None, "SBIN", "SELL", 4, 105, at(1)),
        ],
    )
    a = d["attributions"][execs[1]["exec_id"]]
    assert (a["origin"], a["ownership"], a["reason"]) == (
        "manual",
        "unresolved",
        "unresolved:qty_mismatch",
    )
    assert fa.discretionary_input(execs) == []


def test_strategy_state_without_a_name_is_not_guessed(tmp_path):
    execs, d = _derive(tmp_path, [("o1", "strategy_engine", None, "SBIN", "BUY", 1, 1, at(0))])
    assert d["attributions"][execs[0]["exec_id"]]["reason"] == "unresolved:strategy_unnamed"
