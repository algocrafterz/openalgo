"""Live Tail blueprint: /live-tail page data and the one guarded Flattrade order route.

The only route that writes an order is POST /api/ops/live-tail/place (entry + automatic protective SL). The
settings / mode POSTs only store page settings in db/live_tail.db. Everything else is a GET.

Independent of analyzer (paper) mode: nothing here reads the analyzer flag or the sandbox.

Session-authenticated, UI-only (same pattern as blueprints/not_traded.py). All logic is in
services/live_tail_service.py; audit rows go to db/live_tail.db only. The POST routes carry the
same CSRF protection as every other web POST (the page's webClient sends the token).
"""

import os

from flask import Blueprint, Response, jsonify, request, session

from database.auth_db import get_auth_token
from limiter import limiter
from services import live_tail_service as svc
from utils.logging import get_logger
from utils.session import check_session_validity

logger = get_logger(__name__)

live_tail_bp = Blueprint("live_tail_bp", __name__, url_prefix="/")

LIVE_TAIL_READ_LIMIT = os.getenv("LIVE_TAIL_READ_LIMIT", "60 per minute")
LIVE_TAIL_WRITE_LIMIT = os.getenv("LIVE_TAIL_WRITE_LIMIT", "10 per minute")


def make_ctx() -> svc.Ctx:
    """Build the per-request context from the logged-in session (patched in tests)."""
    username = session.get("user")
    broker = session.get("broker") or ""
    token = get_auth_token(username) if username else None
    port = svc.FlattradePort(token, broker)
    return svc.Ctx(username=username or "", broker=broker, auth_token=token, port=port)


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@live_tail_bp.route("/api/ops/live-tail/signals", methods=["GET"])
@check_session_validity
@limiter.limit(LIVE_TAIL_READ_LIMIT)
def signals():
    """?day=YYYY-MM-DD shows that date (view only unless it is today)."""
    try:
        return jsonify(
            {
                "status": "success",
                "data": svc.signals_payload(make_ctx(), request.args.get("day") or None),
            }
        )
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception:
        logger.exception("Live Tail signals failed")
        return jsonify({"status": "error", "message": "The signals could not be loaded."}), 500


@live_tail_bp.route("/api/ops/live-tail/place", methods=["POST"])
@check_session_validity
@limiter.limit(LIVE_TAIL_WRITE_LIMIT)
def place():
    body = _body()
    expected = body.get("expected_qty")
    try:
        expected = int(expected) if expected is not None else None
    except (TypeError, ValueError):
        expected = None
    try:
        http, out = svc.place_entry(
            make_ctx(),
            str(body.get("signal_id") or ""),
            str(body.get("idempotency_key") or ""),
            expected,
            grade_override=body.get("grade_override") is True,
        )
        return jsonify(out), http
    except Exception:
        logger.exception("Live Tail place failed")
        return jsonify(
            {
                "status": "error",
                "code": "internal",
                "message": "Order request failed. Check the order book before trying again.",
            }
        ), 500


def _username() -> str:
    return str(session.get("user") or "")


@live_tail_bp.route("/api/ops/live-tail/settings", methods=["GET"])
@check_session_validity
@limiter.limit(LIVE_TAIL_READ_LIMIT)
def get_settings():
    return jsonify({"status": "success", "data": svc.settings_payload()})


@live_tail_bp.route("/api/ops/live-tail/settings", methods=["POST"])
@check_session_validity
@limiter.limit(LIVE_TAIL_WRITE_LIMIT)
def save_settings():
    try:
        http, out = svc.save_settings(_body(), _username())
        return jsonify(out), http
    except Exception:
        logger.exception("Live Tail settings save failed")
        return jsonify(
            {"status": "error", "code": "internal", "message": "Settings could not be saved."}
        ), 500


@live_tail_bp.route("/api/ops/live-tail/mode", methods=["POST"])
@check_session_validity
@limiter.limit(LIVE_TAIL_WRITE_LIMIT)
def set_mode():
    body = _body()
    try:
        http, out = svc.set_mode(
            str(body.get("mode") or ""), _username(), str(body.get("confirm") or "")
        )
        return jsonify(out), http
    except Exception:
        logger.exception("Live Tail mode switch failed")
        return jsonify(
            {"status": "error", "code": "internal", "message": "The mode could not be changed."}
        ), 500


def _perf():
    a = request.args
    return svc.performance_payload(
        a.get("preset") or "today",
        a.get("start") or None,
        a.get("end") or None,
        (a.get("include_dry") or "").lower() in ("1", "true", "yes"),
        svc.now_ist().strftime("%Y-%m-%d"),
    )


@live_tail_bp.route("/api/ops/live-tail/performance", methods=["GET"])
@check_session_validity
@limiter.limit(LIVE_TAIL_READ_LIMIT)
def performance():
    try:
        return jsonify({"status": "success", "data": _perf()})
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception:
        logger.exception("Live Tail performance failed")
        return jsonify({"status": "error", "message": "Performance could not be computed."}), 500


@live_tail_bp.route("/api/ops/live-tail/performance.csv", methods=["GET"])
@check_session_validity
@limiter.limit(LIVE_TAIL_READ_LIMIT)
def performance_csv():
    try:
        data = _perf()
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception:
        logger.exception("Live Tail performance export failed")
        return jsonify({"status": "error", "message": "Export failed."}), 500
    name = f"live_tail_{data['from']}_{data['to']}.csv"
    return Response(
        svc.performance_csv(data),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={name}"},
    )
