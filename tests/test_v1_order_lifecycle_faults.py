"""Faults in the life of one order: lost replies, re-placed orders, refused closes, a closed market, holidays."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import services.lebprime_live.service as svc
from services.indicator_lab.models import ZoneEvent
from tests import test_lebprime_orphan_positions as orphan
from tests.test_lebprime_fast_polling import _stop_setup
from tests.test_lebprime_live_v3_4_0 import _limit_event, _zone
from tests.test_v1_pending_resize import LATER, NOW, _history, _setup as _resize_setup
from tests.test_v1_review_fixes import _live
from tests.test_window_restore import AFTER, IN_ROLLOVER, _cancelled_by_window, _rows, _setup

UTC = timezone.utc
CLOSED = SimpleNamespace(retcode=10018, comment="Market closed")


@pytest.fixture()
def clock(monkeypatch):
    now = {"t": datetime(2026, 12, 7, 20, 0, tzinfo=UTC)}
    monkeypatch.setattr(svc, "_utc_now", lambda: now["t"])
    return now


# ------------------------------------------------------------------ lost reply on a new order
def test_order_with_a_lost_reply_is_adopted_and_not_called_rejected(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors)
    connector = connectors["XAUUSD"]
    accept = connector.send_order

    def lost(request, dry_run=False):
        accept(request)
        raise RuntimeError("connection reset")

    connector.send_order = lost
    zone = _zone("XAU-1M-B-0917-LOST", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    assert service.repository.broker_entry(zone.engine_zone_id, 1)["broker_status"] == "PLACING"
    assert len(connector.sent) == 1                      # nothing is resent while the outcome is unknown
    service._reconcile_broker_execution(datetime.now(UTC))
    row = service.repository.broker_entry(zone.engine_zone_id, 1)
    assert row["broker_status"] == "PENDING" and row["mt5_order_ticket"] == "1001"


# ------------------------------------------------------------------ re-placed orders
def test_old_cancelled_order_does_not_cancel_the_new_one(tmp_path, clock):
    service, connectors, context, zone = _setup(tmp_path)
    connector = connectors["XAUUSD"]
    _cancelled_by_window(service, connectors, context, zone)
    for item in connector.orders_history:
        item.state = connector.mt5.ORDER_STATE_CANCELED
    service._restore_window_cancelled_zones(AFTER)
    connector.pending = []                               # the open-orders list lags behind by one read
    service._reconcile_broker_execution(AFTER)
    assert all(row["broker_status"] == "PENDING" for row in _rows(service, zone))


def test_a_zone_can_be_restored_on_a_second_day(tmp_path, clock):
    service, connectors, context, zone = _setup(tmp_path)
    connector = connectors["XAUUSD"]
    for day in (0, 1):
        now = IN_ROLLOVER + timedelta(days=day)
        if day == 0:
            _cancelled_by_window(service, connectors, context, zone)
        else:
            service._apply_order_window_guards(now)
            for row in _rows(service, zone):
                connector.orders_history.append(SimpleNamespace(ticket=int(row["mt5_order_ticket"]), order=int(row["mt5_order_ticket"]), comment=row["comment"], magic=234000, state=4))
        for item in connector.orders_history:
            item.state = connector.mt5.ORDER_STATE_CANCELED
        assert connector.pending == []
        service._restore_window_cancelled_zones(AFTER + timedelta(days=day))
        assert len(connector.pending) == len(_rows(service, zone))
        assert all(row["broker_status"] == "PENDING" for row in _rows(service, zone))


def test_wide_spread_at_the_restore_does_not_lose_the_order(tmp_path, clock):
    service, connectors, context, zone = _setup(tmp_path)
    connector = connectors["XAUUSD"]
    _cancelled_by_window(service, connectors, context, zone)
    clock["t"] = AFTER
    good, connector.tick = connector.tick, SimpleNamespace(bid=109.0, ask=119.0)
    service._restore_window_cancelled_zones(AFTER)
    assert connector.pending == []
    connector.tick = good
    service._restore_window_cancelled_zones(AFTER + timedelta(minutes=2))
    assert len(connector.pending) == len(_rows(service, zone))


def test_broker_error_at_the_restore_does_not_lose_the_order(tmp_path, clock):
    service, connectors, context, zone = _setup(tmp_path)
    connector = connectors["XAUUSD"]
    _cancelled_by_window(service, connectors, context, zone)
    clock["t"] = AFTER
    def down(): raise RuntimeError("gateway down")
    read, connector.get_bot_deal_history = connector.get_bot_deal_history, down
    service._restore_window_cancelled_zones(AFTER)
    connector.get_bot_deal_history = read
    service._restore_window_cancelled_zones(AFTER + timedelta(minutes=2))
    assert len(connector.pending) == len(_rows(service, zone))


def test_resized_order_comes_back_when_the_balance_allows_it(tmp_path):
    service, connector, zones = _resize_setup(tmp_path, n=1)
    connector.balance = 5.0                              # not even the minimum lot
    assert service._resize_pending_to_balance(NOW) == 1
    _history(service, connector, zones)
    service._restore_window_cancelled_zones(NOW)
    assert connector.pending == []
    connector.balance = 500.0
    service._restore_window_cancelled_zones(LATER + timedelta(minutes=5))
    assert [order.volume_initial for order in connector.pending] == [0.5]


def test_growing_a_waiting_order_is_optional(tmp_path):
    service, connector, _ = _resize_setup(tmp_path / "a", n=1)
    connector.balance = 2000.0
    assert service._resize_pending_to_balance(NOW) == 0                                  # as today
    service, connector, zones = _resize_setup(tmp_path / "b", n=1, allow_grow=True)
    connector.balance = 2000.0
    assert service._resize_pending_to_balance(NOW) == 1
    _history(service, connector, zones)
    service._restore_window_cancelled_zones(LATER)
    assert [order.volume_initial for order in connector.pending] == [2.0]


def test_new_zone_refused_for_a_wide_spread_is_retried_only_when_switched_on(tmp_path, clock):
    for on in (False, True):
        service, connectors, context, zone = _setup(tmp_path / str(on), zone_id=f"XAU-1M-B-1207-SPR{int(on)}")
        service.config["lebprime_v3_4_0"]["retry_transient_blocks"] = on
        connector = connectors.setdefault("XAUUSD", service._connector("XAUUSD"))
        good, connector.tick = connector.tick, SimpleNamespace(bid=109.0, ask=119.0)
        service._register_limit(context, zone, _limit_event(zone), execute=True)
        connector.tick = good
        service._restore_window_cancelled_zones(clock["t"] + timedelta(minutes=2))
        assert bool(connector.pending) is on


# ------------------------------------------------------------------ refused closes
def test_refused_close_is_sent_again(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path)
    answers = [(False, SimpleNamespace(retcode=10004)), (True, SimpleNamespace(retcode=10009))]
    tried = []
    connector.close_position = lambda ticket, comment=None: tried.append((str(ticket), comment)) or answers.pop(0)
    service._track_lifecycle(context, zone, ZoneEvent(zone.engine_zone_id, 9, "2026-09-17T08:09:00+00:00", "SL_HIT", price=99.0), execute=True)
    service.manage_stops(force=True)
    assert tried == [("3001", "LP340-SL_HIT")] * 2
    service.manage_stops(force=True)
    assert len(tried) == 2 and service._pending_closes == {}


# ------------------------------------------------------------------ closed market
def test_closed_market_is_asked_once_and_again_at_the_first_new_quote(tmp_path, clock):
    service, connectors, context, zone = _setup(tmp_path)
    connector = connectors.setdefault("XAUUSD", service._connector("XAUUSD"))
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    accept, tried = connector.cancel_pending_order, []
    connector.cancel_pending_order = lambda ticket: tried.append(ticket) or (False, CLOSED)
    connector.tick = SimpleNamespace(bid=109.8, ask=110.0, time=1)
    clock["t"] = IN_ROLLOVER
    for _ in range(20):
        service._apply_order_window_guards(IN_ROLLOVER)
    assert len(tried) == 1
    connector.cancel_pending_order = accept
    connector.tick = SimpleNamespace(bid=109.8, ask=110.0, time=2)      # reopened
    service._apply_order_window_guards(IN_ROLLOVER)
    assert connector.pending == []


def test_weekend_close_is_not_repeated_while_the_market_is_closed(tmp_path, clock):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True})
    connectors["XAUUSD"].positions.append(SimpleNamespace(ticket=5, type=1, volume=0.03, price_open=1.0, sl=2.0, comment=""))
    tried = []
    connectors["XAUUSD"].close_position = lambda ticket, comment=None: tried.append(ticket) or (False, CLOSED)
    clock["t"] = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    for _ in range(10):
        service._apply_order_window_guards(clock["t"])
    assert len(tried) == 1


def test_holiday_window_pulls_orders_before_an_early_close(tmp_path, clock):
    service, connectors, context, zone = _setup(tmp_path)
    connector = connectors.setdefault("XAUUSD", service._connector("XAUUSD"))
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    early = datetime(2026, 11, 26, 17, 35, tzinfo=UTC)                  # Thanksgiving Thursday, 12:35 New York
    service._apply_order_window_guards(early)
    assert connector.pending                                           # no window configured: as today
    service.config["lebprime_v3_4_0"]["rollover_guard"]["holiday_windows"] = [{"start": "2026-11-26T12:30", "end": "2026-11-26T18:15"}]
    service._apply_order_window_guards(early)
    assert connector.pending == []


# ------------------------------------------------------------------ 1R with the candle-close stop
def test_break_even_uses_the_real_stop_and_not_the_emergency_stop(tmp_path):
    service, _, zone, connector = _stop_setup(tmp_path, bid=102.5, profit_lock=True)
    service.config["lebprime_v3_4_0"]["profit_lock"] = {"enabled": True, "trigger_r": 1.0, "keep_fraction": 0.0, "floor_r": 0.1}
    connector.positions[0].price_open, connector.positions[0].sl = 102.0, 96.0
    row = service.repository.broker_entry(zone.engine_zone_id, 1)
    row["sl"] = 96.0                                                    # emergency stop at 2R; the zone stop is 99
    service.repository.upsert_broker_entry(row)
    connector.tick = SimpleNamespace(bid=105.0, ask=105.2)              # +1R
    service.manage_stops(force=True)
    assert connector.modified == [("3001", 102.3, "LP340-LOCK")]


# ------------------------------------------------------------------ fill candle
def test_fill_candle_high_is_not_profit_when_switched_on(tmp_path):
    service, _, zone, connector = orphan._setup(tmp_path)
    context = service.contexts["XAUUSD-M1"]
    bars = context.engine._bars
    bars[1].high = 105.0                                                # before the fill: +2R that never belonged to the trade
    bars[2].high = bars[3].high = 101.5
    fill_time = pd.Timestamp(orphan.FILL_TIME)
    assert service._orphan_trail_stop(context, "BUY", 101.0, 99.0, fill_time)[1]["mfe_r"] == 2.0      # as today
    context.engine.parameters["mfe_from_fill_close"] = True
    assert service._orphan_trail_stop(context, "BUY", 101.0, 99.0, fill_time)[1]["mfe_r"] == 0.25


# ------------------------------------------------------------------ disk and config
def test_no_new_order_when_the_disk_is_almost_full(tmp_path, monkeypatch):
    connectors = {}
    service = _live(tmp_path, connectors)
    monkeypatch.setattr("shutil.disk_usage", lambda path: SimpleNamespace(total=1, used=1, free=1024))
    zone = _zone("XAU-1M-B-0917-DISK", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    assert connectors["XAUUSD"].sent == []


def test_status_row_that_cannot_be_written_does_not_end_the_scan(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors)
    def full(*_args): raise OSError(28, "No space left on device")
    service._persist_context = full
    ran = []
    service._refresh_risk_guard = lambda now: ran.append(1)
    service.scan_once(datetime(2026, 9, 17, 0, 45, tzinfo=UTC))
    assert ran == [1]


def test_reload_reaches_every_connector_and_says_when_a_restart_is_needed(tmp_path):
    connectors, logged = {}, []
    service = _live(tmp_path, connectors)
    us30 = connectors["US30"]
    us30.symbol, us30.mt5_config = "US30", {"symbol": "US30", "deviation": 1}
    service._log = lambda kind, payload, level="INFO": logged.append(kind)
    strategy = service.config["lebprime_v3_4_0"]
    changed = {**strategy, "parameters": {**strategy["parameters"], "trail_atr_mult": 9.0}}
    service.refresh_config({**service.config, "mt5": {"symbol": "XAUUSD", "deviation": 5}, "lebprime_v3_4_0": changed})
    assert us30.mt5_config == {"symbol": "US30", "deviation": 5}
    assert "lebprime_restart_required" in logged
