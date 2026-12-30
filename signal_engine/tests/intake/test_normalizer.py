"""Tests for signal normalizer — preprocesses noisy messages into canonical format."""


from signal_engine.intake.normalizer import normalize
from signal_engine.intake.parser import parse


class TestNormalizeBasic:
    def test_empty_input(self):
        assert normalize("") == ""

    def test_whitespace_only(self):
        assert normalize("   \n  \n  ") == ""

    def test_none_input(self):
        assert normalize(None) == ""

    def test_already_canonical_passes_through(self):
        text = "ORB LONG\nSymbol: RELIANCE\nEntry: 2500.50\nSL: 2480\nTP: 2540"
        assert normalize(text) == text


class TestPhaseTagStripping:
    """2026-09-23: alerts.py's send() prepends "[PAPER] "/"[LIVE] " to every message it posts
    to the BreakingTrade channels - and the engine's own listener reads those same messages
    back to decide whether to trade. Untagged, parse() never saw the mismatch: confirmed
    against real 2026-09-23 data, 32 BREAKINGTRADE/BREAKINGTRADE-WATCHLIST signals over 3 days,
    0 converted to a trade, because _parse_header() read the tag as the strategy name and the
    real strategy name as the direction.
    """

    def test_strips_paper_tag_and_parses_correctly(self):
        text = (
            "[PAPER] BREAKINGTRADE LONG\nSymbol: BANDHANBNK\nEntry: 191.92\n"
            "SL: 185.42\nTP: 198.46"
        )
        result = normalize(text)
        assert result.startswith("BREAKINGTRADE LONG")
        signal = parse(result)
        assert signal is not None
        assert signal.strategy == "BREAKINGTRADE"
        assert signal.direction.value == "LONG"
        assert signal.symbol == "BANDHANBNK"

    def test_strips_live_tag(self):
        text = "[LIVE] BREAKINGTRADE-WATCHLIST SHORT\nSymbol: FORTIS\nEntry: 889.8\nSL: 898.68\nTP: 884.55"
        result = normalize(text)
        assert result.startswith("BREAKINGTRADE-WATCHLIST SHORT")
        signal = parse(result)
        assert signal is not None
        assert signal.direction.value == "SHORT"

    def test_a_bare_bracketed_strategy_name_is_not_mistaken_for_a_phase_tag(self):
        """Only the exact PAPER/LIVE tag is stripped - a strategy that happens to use brackets
        in its own name must not be silently mangled."""
        text = "[CUSTOM] STRATEGY LONG\nSymbol: TCS\nEntry: 3800\nSL: 3750\nTP: 3900"
        result = normalize(text)
        assert result.startswith("[CUSTOM] STRATEGY LONG")


class TestEmojiStripping:
    def test_strips_green_circle_prefix(self):
        result = normalize("\U0001f7e2 ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620")
        assert result.startswith("ORB LONG")

    def test_strips_red_circle_prefix(self):
        result = normalize("\U0001f534 SMI SHORT\nSymbol: TCS\nEntry: 3800\nSL: 3830\nTP: 3750")
        assert result.startswith("SMI SHORT")

    def test_strips_multiple_emoji_types(self):
        result = normalize("\u2705\u27a1\ufe0f ORB LONG\nSymbol: INFY\nEntry: 1500\nSL: 1480\nTP: 1550")
        assert result.startswith("ORB LONG")

    def test_preserves_key_value_lines(self):
        result = normalize("ORB LONG\nEntry: 394.2\nSL: 390\nTP: 402")
        assert "Entry: 394.2" in result
        assert "SL: 390" in result
        assert "TP: 402" in result


class TestSeparatorRemoval:
    def test_removes_dash_separator(self):
        text = "ORB LONG\n------------------------\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620"
        result = normalize(text)
        assert "---" not in result
        assert "Symbol: SBIN" in result

    def test_removes_equals_separator(self):
        text = "ORB LONG\n========================\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620"
        result = normalize(text)
        assert "===" not in result

    def test_removes_underscore_separator(self):
        text = "ORB LONG\n________________________\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620"
        result = normalize(text)
        assert "___" not in result


class TestPipeDelimitedFirstLine:
    def test_pipe_splits_into_strategy_and_symbol(self):
        text = "ORB LONG | NATIONALUM\nEntry: 394.2\nSL: 390\nTP: 402.56"
        result = normalize(text)
        lines = result.splitlines()
        assert lines[0] == "ORB LONG"
        assert "Symbol: NATIONALUM" in result

    def test_pipe_with_emoji_prefix(self):
        text = "\U0001f7e2 ORB LONG | NATIONALUM\n------------------------\nEntry: 394.2\nTP: 402.56\nSL: 390.5"
        result = normalize(text)
        lines = result.splitlines()
        assert lines[0] == "ORB LONG"
        assert "Symbol: NATIONALUM" in result

    def test_pipe_short_signal(self):
        text = "SMI SHORT | HDFCBANK\nEntry: 1600\nSL: 1620\nTP: 1560"
        result = normalize(text)
        lines = result.splitlines()
        assert lines[0] == "SMI SHORT"
        assert "Symbol: HDFCBANK" in result

    def test_pipe_not_applied_to_non_first_lines(self):
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nNotes: use | for exit\nSL: 590\nTP: 620"
        result = normalize(text)
        assert "Notes: use | for exit" in result


class TestWhitespaceHandling:
    def test_strips_leading_trailing_whitespace_on_lines(self):
        text = "  ORB LONG  \n  Symbol: SBIN  \n  Entry: 600  \n  SL: 590  \n  TP: 620  "
        result = normalize(text)
        for line in result.splitlines():
            assert line == line.strip()

    def test_removes_blank_lines(self):
        text = "ORB LONG\n\nSymbol: SBIN\n\nEntry: 600\nSL: 590\nTP: 620"
        result = normalize(text)
        assert "\n\n" not in result


class TestTargetToTPAlias:
    """Backward compatibility: 'Target:' in old messages becomes 'TP:'."""

    def test_target_renamed_to_tp(self):
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\nTarget: 620"
        result = normalize(text)
        assert "TP: 620" in result
        assert "Target" not in result

    def test_target_case_insensitive(self):
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\ntarget: 620"
        result = normalize(text)
        assert "TP: 620" in result

    def test_tp_stays_as_tp(self):
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620"
        result = normalize(text)
        assert "TP: 620" in result

    def test_target_alias_full_pipeline(self):
        """Old format with Target: should parse correctly after normalize."""
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\nTarget: 620"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.tp == 620.0


class TestRealWorldSmidestn:
    """End-to-end tests with the actual smidestn channel format."""

    def test_smidestn_long_signal(self):
        text = (
            "\U0001f7e2 ORB LONG | NATIONALUM\n"
            "------------------------\n"
            "Entry: 394.2\n"
            "TP: 402.56\n"
            "SL: 390.5"
        )
        result = normalize(text)
        assert "ORB LONG" in result
        assert "Symbol: NATIONALUM" in result
        assert "Entry: 394.2" in result
        assert "TP: 402.56" in result
        assert "SL: 390.5" in result

    def test_smidestn_short_signal(self):
        text = (
            "\U0001f534 SMI SHORT | TCS\n"
            "------------------------\n"
            "Entry: 3800\n"
            "TP: 3750\n"
            "SL: 3830"
        )
        result = normalize(text)
        assert "SMI SHORT" in result
        assert "Symbol: TCS" in result


class TestNormalizeThenParse:
    """Integration tests: normalize() -> parse() produces valid Signal objects."""

    def test_smidestn_long_parses_successfully(self):
        text = (
            "\U0001f7e2 ORB LONG | NATIONALUM\n"
            "------------------------\n"
            "Entry: 394.2\n"
            "TP: 402.56\n"
            "SL: 390.5"
        )
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.strategy == "ORB"
        assert signal.direction.value == "LONG"
        assert signal.symbol == "NATIONALUM"
        assert signal.entry == 394.2
        assert signal.tp == 402.56
        assert signal.sl == 390.5

    def test_smidestn_short_parses_successfully(self):
        text = (
            "\U0001f534 SMI SHORT | HDFCBANK\n"
            "------------------------\n"
            "Entry: 1600\n"
            "TP: 1560\n"
            "SL: 1620"
        )
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.strategy == "SMI"
        assert signal.direction.value == "SHORT"
        assert signal.symbol == "HDFCBANK"

    def test_canonical_format_parses_identically(self):
        text = "ORB LONG\nSymbol: RELIANCE\nEntry: 2500.50\nSL: 2480\nTP: 2540"
        signal_direct = parse(text)
        signal_normalized = parse(normalize(text))
        assert signal_direct is not None
        assert signal_normalized is not None
        assert signal_direct.strategy == signal_normalized.strategy
        assert signal_direct.symbol == signal_normalized.symbol
        assert signal_direct.entry == signal_normalized.entry

    def test_tradingview_canonical_format(self):
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.symbol == "SBIN"


class TestTPHitMessages:
    """TP HIT alerts from TradingView PineScript — normalize to strategy-specific EXIT signals."""

    # --- Backward compat: bare TP HIT without strategy prefix (old format) ---
    def test_bare_tp1_hit_defaults_to_orb(self):
        """Bare 'TP1 HIT | SYMBOL' (no strategy prefix) defaults to ORB for backward compat."""
        text = "✅ TP1 HIT | TMPV\n------------------------\n🟢 LONG | Entry: 305.10\nExit: 302.76"
        result = normalize(text)
        assert "ORB EXIT" in result
        assert "Symbol: TMPV" in result

    def test_bare_tp1_5_hit_defaults_to_orb(self):
        text = "✅ TP1.5 HIT | ASHOKLEY\n------------------------\n🔴 SHORT | Entry: 164.61\nExit: 163.46"
        result = normalize(text)
        assert "ORB EXIT" in result
        assert "Symbol: ASHOKLEY" in result

    def test_tp_hit_without_emoji_defaults_to_orb(self):
        text = "TP1 HIT | SBIN\nEntry: 600.0"
        result = normalize(text)
        assert "ORB EXIT" in result
        assert "Symbol: SBIN" in result

    # --- Strategy-prefixed TP HIT (new format, post PineScript update) ---
    def test_orb_tp1_hit_normalized_as_orb_exit(self):
        """'✅ ORB TP1 HIT | SYMBOL' -> 'ORB EXIT' with TpLevel: TP1 and numeric Exit -> TP."""
        text = "✅ ORB TP1 HIT | TMPV\n------------------------\n🟢 LONG | Entry: 305.10\nExit: 302.76"
        result = normalize(text)
        assert result == "ORB EXIT\nSymbol: TMPV\nEntry: 0.0\nSL: 0.0\nTP: 302.76\nTpLevel: TP1"

    def test_rsi_tp_mr_tp1_hit_normalized_as_rsi_exit(self):
        """'RSI-TP-MR TP1 HIT | SYMBOL' -> 'RSI-TP-MR EXIT' with TpLevel: TP1."""
        text = "RSI-TP-MR TP1 HIT | HDFCBANK\n------------------------\nExit: close > 5 SMA\nP&L: +33.20"
        result = normalize(text)
        assert result == "RSI-TP-MR EXIT\nSymbol: HDFCBANK\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1"

    def test_orb_tp1_5_hit_normalized(self):
        text = "✅ ORB TP1.5 HIT | NATIONALUM"
        result = normalize(text)
        assert result == "ORB EXIT\nSymbol: NATIONALUM\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1.5"

    # --- Mandatory fields synthesized as 0.0 ---
    def test_tp_hit_contains_mandatory_exit_fields(self):
        """Parser requires Entry/SL/TP even for EXIT — normalizer synthesizes them as 0.0."""
        text = "✅ ORB TP1 HIT | TMPV\nEntry: 305.10"
        result = normalize(text)
        assert "Entry: 0.0" in result
        assert "SL: 0.0" in result
        assert "TP: 0.0" in result

    def test_exit_price_absent_falls_back_to_zero(self):
        """No Exit: line in body -> TP stays 0.0 (non-numeric exit like SL reconcile)."""
        text = "ORB TP1 HIT | SBIN"
        result = normalize(text)
        assert "TP: 0.0" in result

    def test_non_numeric_exit_ignored(self):
        """Exit: close > 5 SMA is non-numeric — TP stays 0.0."""
        text = "RSI-TP-MR TP1 HIT | HDFCBANK\nExit: close > 5 SMA"
        result = normalize(text)
        assert "TP: 0.0" in result

    # --- Full pipeline tests ---
    def test_orb_tp_hit_parses_as_orb_exit_signal(self):
        """Full pipeline: ORB TP1 HIT -> normalize -> parse -> ORB EXIT signal with exit price."""
        text = "✅ ORB TP1 HIT | TMPV\n------------------------\n🟢 LONG | Entry: 305.10\nExit: 302.76"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.direction.value == "EXIT"
        assert signal.strategy == "ORB"
        assert signal.symbol == "TMPV"
        assert signal.tp == 302.76

    def test_rsi_tp_hit_parses_as_rsi_exit_signal(self):
        """Full pipeline: RSI-TP-MR TP1 HIT -> normalize -> parse -> RSI-TP-MR EXIT signal."""
        text = "RSI-TP-MR TP1 HIT | HDFCBANK\n------------------------\nExit: close > 5 SMA\nP&L: +33.20"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.direction.value == "EXIT"
        assert signal.strategy == "RSI-TP-MR"
        assert signal.symbol == "HDFCBANK"

    # --- tp_level extraction ---
    def test_tp1_hit_carries_tp_level_in_output(self):
        """Normalized output must include TpLevel: TP1 so parser can pass it to Signal."""
        text = "ORB TP1 HIT | RELIANCE"
        result = normalize(text)
        assert "TpLevel: TP1" in result

    def test_tp2_hit_carries_tp_level(self):
        text = "RSI-TP-MR TP2 HIT | HDFCBANK"
        result = normalize(text)
        assert "TpLevel: TP2" in result

    def test_tp1_5_hit_carries_tp_level(self):
        text = "ORB TP1.5 HIT | TMPV"
        result = normalize(text)
        assert "TpLevel: TP1.5" in result

    def test_tp_level_parsed_into_signal(self):
        """Full pipeline: TP level flows through to Signal.tp_level."""
        text = "ORB TP2 HIT | RELIANCE"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.tp_level == "TP2"

    def test_non_tp_hit_signal_has_no_tp_level(self):
        """Regular entry/exit signals have no tp_level."""
        text = "ORB LONG\nSymbol: SBIN\nEntry: 600\nSL: 590\nTP: 620"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.tp_level is None

    def test_sl_hit_normalized_as_exit(self):
        """SL HIT from TradingView -> EXIT signal so engine can reconcile tracker state."""
        text = "❌ SL HIT | TMPV\n------------------------\n🟢 LONG | Entry: 305.10\nExit: 307.44"
        result = normalize(text)
        assert "ORB EXIT" in result
        assert "Symbol: TMPV" in result
        assert "TpLevel: SL" in result

    def test_sl_hit_parses_as_exit_signal(self):
        """Full pipeline: SL HIT -> normalize -> parse -> EXIT signal."""
        text = "❌ SL HIT | TMPV\n------------------------\n🟢 LONG | Entry: 305.10\nExit: 307.44"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.direction.value == "EXIT"
        assert signal.symbol == "TMPV"
        assert signal.tp_level == "SL"

    def test_orb_sl_hit_uses_strategy_prefix(self):
        """Strategy-prefixed SL HIT uses the correct strategy."""
        text = "❌ ORB SL HIT | HUDCO"
        result = normalize(text)
        assert result == "ORB EXIT\nSymbol: HUDCO\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: SL"


class TestSwingExitFormat:
    """Tests for RSI-TP-MR alert format (RSI(2) strategy entry/exit signals)."""

    def test_exit_pipe_format_normalizes(self):
        text = "RSI-TP-MR EXIT | RELIANCE\n------------------------\nEntry: 1500\nSL: 1420\nTP: 1545\nProduct: CNC"
        result = normalize(text)
        lines = result.splitlines()
        assert lines[0] == "RSI-TP-MR EXIT"
        assert "Symbol: RELIANCE" in result

    def test_exit_pipe_format_parses(self):
        text = "RSI-TP-MR EXIT | RELIANCE\n------------------------\nEntry: 1500\nSL: 1420\nTP: 1545\nProduct: CNC"
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.strategy == "RSI-TP-MR"
        assert signal.direction.value == "EXIT"
        assert signal.symbol == "RELIANCE"
        assert signal.product == "CNC"

    def test_rsi_tp_mr_long_entry_format(self):
        """Entry alert from RSI(2) PineScript v2."""
        text = (
            "RSI-TP-MR LONG | HDFCBANK\n"
            "------------------------\n"
            "Entry: 1542.30\n"
            "SL: 1420.00\n"
            "TP: 1575.50\n"
            "Product: CNC\n"
            "------------------------\n"
            "Risk: 122.30 | Reward: 33.20\n"
            "R:R 1:0.3\n"
            "RSI(2): 3.8\n"
            "Exit: close > 5 SMA (CNC delivery)\n"
            "------------------------\n"
            "15:25 IST\n"
            "https://www.tradingview.com/chart/?symbol=NSE:HDFCBANK&interval=D"
        )
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.strategy == "RSI-TP-MR"
        assert signal.direction.value == "LONG"
        assert signal.symbol == "HDFCBANK"
        assert signal.entry == 1542.30
        assert signal.sl == 1420.00
        assert signal.tp == 1575.50
        assert signal.product == "CNC"

    def test_rsi_tp_mr_exit_with_extras(self):
        """Exit alert from RSI(2) PineScript v2 — extra lines ignored by parser."""
        text = (
            "RSI-TP-MR EXIT | HDFCBANK\n"
            "------------------------\n"
            "Entry: 1542.30\n"
            "SL: 1420.00\n"
            "TP: 1575.50\n"
            "Product: CNC\n"
            "------------------------\n"
            "Exit: 1578.50\n"
            "Reason: Close > 5 SMA\n"
            "P&L: +36.20 (+2.3%)\n"
            "Bars held: 4\n"
            "------------------------\n"
            "15:25 IST"
        )
        signal = parse(normalize(text))
        assert signal is not None
        assert signal.strategy == "RSI-TP-MR"
        assert signal.direction.value == "EXIT"
        assert signal.symbol == "HDFCBANK"
        assert signal.entry == 1542.30
        assert signal.sl == 1420.00
        assert signal.tp == 1575.50
        assert signal.product == "CNC"
