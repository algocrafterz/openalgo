"""Phase S: the order sender accepts exactly NSE+MIS and NSE+CNC, nothing else.

Covers the pure helper route_refusal, the MIS end-of-day predicate, the sender's final
enforcement in send_order, the retry wrapper, the untouched cancel calls and the fail-fast
configuration check.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from signal_engine.engine import executor
from signal_engine.engine.executor import (
    ALLOWED_ORDER_EXCHANGE,
    route_refusal,
    send_order,
    validate_order_scope_config,
)
from signal_engine.engine.models import Action, Order, OrderStatus


def _order(exchange="NSE", product="MIS", symbol="SBIN") -> Order:
    # model_construct: the refused values (None, non-str) are not valid Order fields.
    return Order.model_construct(
        symbol=symbol, exchange=exchange, action=Action.SELL, quantity=10, price=0.0,
        order_type="MARKET", product=product, strategy_tag="BREAKOUT-PY", trigger_price=0.0,
    )


class TestRouteRefusal:
    def test_constants(self):
        assert ALLOWED_ORDER_EXCHANGE == "NSE"
        assert set(executor.ALLOWED_ORDER_PRODUCTS) == {"MIS", "CNC"}

    @pytest.mark.parametrize("exchange,product", [("NSE", "MIS"), ("NSE", "CNC")])
    def test_the_two_accepted_combinations_pass(self, exchange, product):
        assert route_refusal(exchange, product) is None

    @pytest.mark.parametrize("exchange", ["BSE", "NFO", "NSE_INDEX", "BSE_INDEX", "MCX", "CDS", "BFO"])
    @pytest.mark.parametrize("product", ["MIS", "CNC"])
    def test_other_exchanges_refused(self, exchange, product):
        reason = route_refusal(exchange, product)
        assert reason and reason.isascii()
        assert repr(exchange) in reason

    @pytest.mark.parametrize("product", ["NRML", "MTF", "XYZ", "CO", "BO"])
    def test_other_products_refused(self, product):
        reason = route_refusal("NSE", product)
        assert reason and reason.isascii()
        assert repr(product) in reason

    @pytest.mark.parametrize(
        "exchange,product",
        [
            (None, "MIS"), ("NSE", None), ("", "MIS"), ("NSE", ""), (" ", "MIS"), ("NSE", " "),
            ("nse", "MIS"), ("NSE", "mis"), (" NSE", "MIS"), ("NSE", "MIS "), ("NSE ", "MIS"),
            ("NSE", "Mis"), ("NSE", "cnc"), ("NSE", "Cnc"), ("NSE", " CNC"), ("NSE", "CNC "),
            ("nse", "CNC"), (" NSE", "CNC"), ("NSE ", "CNC"), (None, "CNC"), ("", "CNC"),
            (1, "MIS"), ("NSE", 1), (b"NSE", "MIS"), ("NSE", b"MIS"), (["NSE"], "MIS"),
            ("NSE", b"CNC"), ("NSE", ["CNC"]),
            (None, None),
        ],
    )
    def test_inexact_or_non_str_values_refused(self, exchange, product):
        reason = route_refusal(exchange, product)
        assert reason is not None and reason.isascii()

    def test_message_states_what_it_is_not(self):
        assert "only NSE exchange + MIS or CNC product is allowed" in route_refusal("BSE", "MIS")
        assert "only NSE exchange + MIS or CNC product is allowed" in route_refusal("NSE", "NRML")
        doc = route_refusal.__doc__
        assert "ETF" in doc and "special series" in doc


class TestMisEodLeg:
    """The MIS end-of-day close takes NSE+MIS legs only; CNC is valid for the sender, not for EOD."""

    @pytest.mark.parametrize(
        "exchange,product,expected",
        [("NSE", "MIS", True), ("NSE", "CNC", False), ("BSE", "MIS", False), ("NSE", "NRML", False),
         ("nse", "MIS", False), ("NSE", "mis", False), (" NSE", "MIS", False), ("NSE", "MIS ", False),
         (None, "MIS", False), ("NSE", None, False), ("", "", False), (1, 2, False)],
    )
    def test_only_exact_nse_mis_is_an_eod_leg(self, exchange, product, expected):
        assert executor.is_mis_eod_leg(exchange, product) is expected

    def test_every_eod_leg_is_valid_for_the_sender(self):
        assert route_refusal("NSE", "MIS") is None and executor.is_mis_eod_leg("NSE", "MIS")
        assert route_refusal("NSE", "CNC") is None and not executor.is_mis_eod_leg("NSE", "CNC")


class TestSender:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exchange,product",
        [("BSE", "MIS"), ("BSE", "CNC"), ("NSE", "NRML"), ("NFO", "MIS"), (None, "MIS"),
         ("NSE", ""), ("nse", "MIS"), ("NSE", "cnc"), ("NSE", "Mis")],
    )
    async def test_refusal_builds_no_client_and_posts_nothing(self, exchange, product):
        client_cls = MagicMock(side_effect=AssertionError("an HTTP client was constructed"))
        payload_builder = MagicMock(side_effect=AssertionError("a payload was built"))
        lines = []
        sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])))
        try:
            with patch.object(executor.httpx, "AsyncClient", client_cls), \
                 patch.object(executor, "_placeorder_payload", payload_builder):
                result = await send_order(_order(exchange, product))
        finally:
            logger.remove(sink)
        client_cls.assert_not_called()
        payload_builder.assert_not_called()
        assert result.status == OrderStatus.REJECTED
        assert result.inflight is False
        assert result.order_id == ""
        assert result.message == (
            "order blocked: only NSE exchange + MIS or CNC product is allowed "
            f"(exchange={exchange!r}, product={product!r})"
        )
        assert "duplicate order in flight" not in result.message.lower()
        errors = [m for lvl, m in lines if lvl == "ERROR"]
        assert len(errors) == 1 and errors[0].isascii()
        assert "order blocked" in errors[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("product", ["MIS", "CNC"])
    async def test_nse_mis_and_nse_cnc_payloads_are_sent(self, product):
        sent = {}

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/json"}
            text = ""

            def json(self):
                return {"status": "success", "orderid": "42"}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None):
                sent["url"], sent["json"] = url, json
                return _Resp()

        fake = MagicMock(openalgo_base_url="http://x", openalgo_api_key="KEY", order_timeout=5.0)
        with patch.object(executor.httpx, "AsyncClient", _Client), \
             patch.object(executor, "settings", fake):
            result = await send_order(_order("NSE", product))
        assert result.status == OrderStatus.SUCCESS and result.order_id == "42"
        assert sent["url"].endswith("/api/v1/placeorder")
        assert sent["json"]["exchange"] == "NSE" and sent["json"]["product"] == product

    @pytest.mark.asyncio
    async def test_nse_mis_payload_is_identical_to_before(self):
        sent = {}

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/json"}
            text = ""

            def json(self):
                return {"status": "success", "orderid": "42"}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None):
                sent["url"], sent["json"] = url, json
                return _Resp()

        fake = MagicMock(openalgo_base_url="http://x", openalgo_api_key="KEY", order_timeout=5.0)
        with patch.object(executor.httpx, "AsyncClient", _Client), \
             patch.object(executor, "settings", fake):
            result = await send_order(_order())
        assert result.status == OrderStatus.SUCCESS and result.order_id == "42"
        assert sent["url"].endswith("/api/v1/placeorder")
        assert sent["json"] == {
            "apikey": "KEY", "strategy": "BREAKOUT-PY", "symbol": "SBIN", "action": "SELL",
            "exchange": "NSE", "pricetype": "MARKET", "product": "MIS", "quantity": 10,
            "price": 0.0,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fn,args,endpoint", [
        ("cancel_order", ("OID1", "BREAKOUT-PY"), "cancelorder"),
        ("cancel_all_orders", ("BREAKOUT-PY",), "cancelallorder"),
    ])
    async def test_cancels_take_no_exchange_or_product_and_are_never_refused(self, fn, args, endpoint):
        from signal_engine.engine import api_client

        resp = MagicMock(status_code=200)
        resp.headers = {"content-type": "application/json"}
        resp.json.return_value = {"status": "success"}
        post = AsyncMock(return_value=resp)
        with patch.object(api_client, "_post_tolerant", post):
            ok = await getattr(api_client, fn)(*args)
        assert ok is True
        assert post.await_args.args[0] == endpoint
        assert "exchange" not in post.await_args.args[1]
        assert "product" not in post.await_args.args[1]


class TestRetryWrapper:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("exchange,product", [("BSE", "MIS"), ("NSE", "NRML"), ("BSE", "CNC")])
    async def test_refused_exit_returns_rejected_without_http_or_reconcile(self, exchange, product):
        from signal_engine.engine import main

        client_cls = MagicMock(side_effect=AssertionError("an HTTP client was constructed"))
        reconcile = AsyncMock()
        pos = MagicMock(strategy="BREAKOUT-PY", symbol="SBIN", exchange=exchange, product=product)
        fake_settings = MagicMock(bracket_tp_exit_retries=2, bracket_retry_delay=0.0, order_timeout=1.0)
        with patch.object(executor.httpx, "AsyncClient", client_cls), \
             patch.object(main, "_reconcile_exit", reconcile), \
             patch.object(main, "_settle_prior_uncertain_exit", AsyncMock(return_value=None)), \
             patch.object(main, "settings", fake_settings):
            result = await main._send_exit_with_retries(_order(exchange, product), pos)
        assert result.status == OrderStatus.REJECTED
        assert "order blocked" in result.message
        client_cls.assert_not_called()
        reconcile.assert_not_called()


class TestStartupConfigCheck:
    PROFILES = {"A": "MIS", "B": "", "C": None, "D": "CNC"}

    def test_valid_config_passes(self):
        assert validate_order_scope_config("NSE", "MIS", self.PROFILES) is None

    def test_broker_product_cnc_passes(self):
        assert validate_order_scope_config("NSE", "CNC", self.PROFILES) is None

    def test_empty_profile_product_passes(self):
        assert validate_order_scope_config("NSE", "MIS", {"X": ""}) is None
        assert validate_order_scope_config("NSE", "MIS", {}) is None

    def test_broker_exchange_bse_raises(self):
        with pytest.raises(ValueError, match=r"broker\.exchange='BSE'"):
            validate_order_scope_config("BSE", "MIS", self.PROFILES)

    @pytest.mark.parametrize("bad", ["NRML", "MTF", "mis", "cnc", " CNC", "", None])
    def test_broker_product_not_mis_or_cnc_raises(self, bad):
        with pytest.raises(ValueError, match=rf"broker\.product={bad!r}"):
            validate_order_scope_config("NSE", bad, self.PROFILES)

    @pytest.mark.parametrize("bad", ["NRML", "mis", "cnc", "MTF", " MIS"])
    def test_profile_product_not_mis_or_cnc_raises(self, bad):
        with pytest.raises(ValueError, match=rf"strategy_profiles\.RSI-TP-MR\.product={bad!r}"):
            validate_order_scope_config("NSE", "MIS", {"A": "MIS", "RSI-TP-MR": bad})

    def test_message_is_ascii_and_names_the_allowed_values(self):
        with pytest.raises(ValueError) as exc:
            validate_order_scope_config("NSE", "MIS", {"A": "NRML"})
        assert str(exc.value).isascii()
        assert "MIS" in str(exc.value) and "CNC" in str(exc.value)

    def test_main_aborts_startup_on_bad_config(self):
        from signal_engine.engine import main

        bad = MagicMock(exchange="NSE", product="NRML", strategy_profiles={})
        with patch.object(main, "settings", bad), pytest.raises(SystemExit) as exc:
            main._check_order_scope_config()
        assert "broker.product='NRML'" in str(exc.value)

    def test_main_aborts_startup_on_bse(self):
        from signal_engine.engine import main

        bad = MagicMock(exchange="BSE", product="MIS", strategy_profiles={})
        with patch.object(main, "settings", bad), pytest.raises(SystemExit) as exc:
            main._check_order_scope_config()
        assert "broker.exchange='BSE'" in str(exc.value)

    def test_main_check_passes_on_cnc_config(self):
        from signal_engine.engine import main

        good = MagicMock(exchange="NSE", product="CNC",
                         strategy_profiles={"A": {"tp_levels": {}, "product": "CNC"}})
        with patch.object(main, "settings", good):
            main._check_order_scope_config()

    def test_main_check_passes_on_valid_config(self):
        from signal_engine.engine import main

        good = MagicMock(exchange="NSE", product="MIS",
                         strategy_profiles={"A": {"tp_levels": {}, "product": "MIS"},
                                            "B": {"tp_levels": {}, "product": ""}})
        with patch.object(main, "settings", good):
            main._check_order_scope_config()

    def test_main_calls_the_check_before_startup(self):
        from signal_engine.engine import main

        order = []
        with patch.object(main, "setup_logger", lambda: order.append("logger")), \
             patch.object(main, "_check_order_scope_config", lambda: order.append("check")), \
             patch.object(main.startup, "run_health_check_cli", lambda argv: order.append("cli") or True):
            main.main()
        assert order == ["logger", "check", "cli"]
