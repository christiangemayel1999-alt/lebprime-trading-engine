"""A broker read that fails is not an empty account. MT5 answers None for an error and an empty tuple for "none"."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import main as bot_main
import mt5_connector
from services.indicator_lab.models import ZoneEvent
from tests.test_lebprime_live_v3_4_0 import _limit_event, _zone
from tests.test_v1_review_fixes import _deal, _live

UTC = timezone.utc
NOW = datetime(2026, 12, 23, 14, 30, tzinfo=UTC)
LOST = (-20001, "gateway unavailable")


class _Log:
    def info(self, *_): pass
    warning = error = info
    def structured(self, *_args, **_kwargs): pass


def _down(*_args, **_kwargs):
    raise RuntimeError("positions_get failed: -20001 gateway unavailable")


def _mt5(monkeypatch, error, **answers):
    config = {"mt5": {"symbol": "XAUUSD", "timeout": 1, "magic_number": 7, "tick_retry_delay_seconds": 0}, "logging": {}}
    connector = mt5_connector.MT5Connector(config, _Log())
    monkeypatch.setattr(mt5_connector.mt5, "last_error", lambda: error, raising=False)
    for name, answer in answers.items():
        monkeypatch.setattr(mt5_connector.mt5, name, lambda *a, _answer=answer, **k: _answer, raising=False)
    return connector


@pytest.mark.parametrize("method, call", [("get_bot_positions", "positions_get"), ("get_all_bot_positions", "positions_get"), ("get_pending_orders", "orders_get"),
                                          ("get_bot_order_history", "history_orders_get"), ("get_bot_deal_history", "history_deals_get")])
def test_failed_read_raises_and_empty_read_does_not(monkeypatch, method, call):
    with pytest.raises(RuntimeError, match="gateway unavailable"):
        getattr(_mt5(monkeypatch, LOST, **{call: None}), method)()
    assert getattr(_mt5(monkeypatch, (1, "Success"), **{call: ()}), method)() == []


def test_position_closed_by_hand_is_seen(monkeypatch):
    deals = (SimpleNamespace(position_id=50, magic=7, entry=0, profit=0.0), SimpleNamespace(position_id=50, magic=0, entry=1, profit=-40.0),
             SimpleNamespace(position_id=99, magic=0, entry=1, profit=-5.0))
    assert [d.profit for d in _mt5(monkeypatch, (1, "Success"), history_deals_get=deals).get_bot_deal_history()] == [0.0, -40.0]


def test_new_order_is_not_repeated_after_a_timeout_but_a_close_is(monkeypatch):
    connector = _mt5(monkeypatch, (1, "Success"))
    sent = []
    monkeypatch.setattr(mt5_connector.mt5, "order_send", lambda request: sent.append(request) or SimpleNamespace(retcode=10012, comment="timeout"), raising=False)
    monkeypatch.setattr(mt5_connector.time, "sleep", lambda *_: None)
    monkeypatch.setattr(connector, "get_tick_with_retry", lambda: (SimpleNamespace(bid=1.0, ask=1.1), None))
    connector.safe_order_send({"action": 5, "type": 2, "price": 1.0})
    assert len(sent) == 1
    connector.safe_order_send({"action": 6, "position": 5, "sl": 1.0})
    assert len(sent) == 3


def test_zero_balance_does_not_lift_the_loss_limit(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, risk_limits={"daily_loss_pct": 5})
    connector = connectors["XAUUSD"]
    connector.server_time_offset_seconds = 2 * 3600
    connector.deals = [_deal(1, -600.0, datetime(2026, 12, 23, 11, tzinfo=UTC))]
    service._refresh_risk_guard(NOW)
    assert service.risk_guard["reasons"] == ["DAILY_LOSS_LIMIT"]
    connector.get_account_info = lambda: SimpleNamespace(balance=0.0, equity=0.0)
    service._refresh_risk_guard(NOW)
    assert service.risk_guard["blocked"]
    connector.get_account_info = lambda: None
    service._refresh_risk_guard(NOW)
    assert service.risk_guard["blocked"]


def test_no_new_order_while_the_loss_limits_are_unknown(tmp_path, monkeypatch):
    import services.lebprime_live.service as svc
    monkeypatch.setattr(svc, "_utc_now", lambda: NOW)
    connectors = {}
    service = _live(tmp_path, connectors)
    connector = connectors["XAUUSD"]
    connector.get_bot_deal_history = _down
    context, zone = service.contexts["XAUUSD-M1"], _zone("XAU-1M-B-1223-UNK", "DEMAND", "XAUUSD", "M1", 100, 102)
    connector.get_bot_order_history = lambda: []
    service._find_existing_broker_evidence = lambda *a, **k: None
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    assert connector.sent == []
    assert service.repository.broker_entry(zone.engine_zone_id, 1)["failure_reason"] == "LOSS_LIMITS_UNKNOWN"
    assert service._window_restorable(service.repository.broker_entry(zone.engine_zone_id, 1))   # sent once the limits are known


def test_failed_reconcile_does_not_skip_the_loss_limit(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors)
    context, zone = service.contexts["XAUUSD-M1"], _zone("XAU-1M-B-0917-ISO", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    connectors["XAUUSD"].get_pending_orders = _down
    ran = []
    service._refresh_risk_guard = lambda now: ran.append("risk")
    service._apply_order_window_guards = lambda now: ran.append("window")
    service.scan_once(datetime(2026, 9, 17, 0, 45, tzinfo=UTC))
    assert ran == ["risk", "window"]


def test_event_that_failed_on_a_broker_error_is_retried_on_the_next_scan(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors)
    context, zone = service.contexts["XAUUSD-M1"], _zone("XAU-1M-B-0917-EVT", "DEMAND", "XAUUSD", "M1", 100, 102)
    context.bootstrapped, context.status = True, "HEALTHY"
    context.engine._zones.append(zone)
    connector = connectors["XAUUSD"]
    book, connector.get_pending_orders = connector.get_pending_orders, _down
    context.engine._events.append(_limit_event(zone))
    import pandas as pd
    old = pd.DataFrame([{"time": "2026-09-17T00:00:00Z", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.0}])
    context.last_closed_candle = "2026-09-17T00:00:00+00:00"
    with pytest.raises(RuntimeError):
        service._consume_events(context, execute=True, execution_block_reason=None)
    assert connector.sent == []
    connector.get_pending_orders = book
    service.process_frame(context.key, old)       # no new candle: the waiting event is what is left to do
    assert len(connector.sent) >= 1


def test_startup_does_not_close_journal_trades_when_positions_are_unknown():
    finalized, events = [], []
    bot = SimpleNamespace(demo_mode=False, connector=SimpleNamespace(get_bot_positions=_down), state={},
                          database=SimpleNamespace(get_pending_resolution_trades=lambda: [], get_open_trades=lambda: [{"mt5_ticket": "5", "position_id": "5", "trade_id": "5"}]),
                          _finalize_trade_from_history_row=lambda row, source: finalized.append(row), _record_event=lambda *a, **k: events.append(a))
    bot_main.TradingBot._reconcile_startup_position_state(bot)
    bot_main.TradingBot._reconcile_mt5_positions_with_database(bot)
    assert finalized == [] and len(events) == 2


def test_failed_config_reload_keeps_the_bot_running(monkeypatch):
    def broken(*_args, **_kwargs): raise ValueError("bad config")
    monkeypatch.setattr(bot_main, "load_runtime_config", broken)
    updates = []
    old = {"bot": {"execution_mode": "x"}}
    bot = SimpleNamespace(control_state=SimpleNamespace(load=lambda: {"request_reload_config": True}, update=updates.append), trading_mode="DEMO", state={},
                          config=old, base_dir=".", logger=SimpleNamespace(structured=lambda *a, **k: None), running=True, risk_manager=SimpleNamespace(config=old))
    bot_main.TradingBot._apply_runtime_updates(bot)
    assert bot.config is old and {"request_reload_config": False} in updates
