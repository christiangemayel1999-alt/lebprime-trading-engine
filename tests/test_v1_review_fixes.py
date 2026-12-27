"""Fixes from the 5 Dec 2026 V1 review: broker clock, frame guard, stuck PLACING, risk guard, order windows."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd

import mt5_connector
from tests.test_lebprime_live_v3_4_0 import _FakeConnector, _FakeRiskManager, _limit_event, _service, _zone


def _live(tmp_path, connectors, **strategy):
    service = _service(tmp_path, enabled=True, mode="LIVE",
                       connector_factory=lambda mapping: connectors.setdefault(mapping.logical_symbol, _FakeConnector(mapping)),
                       risk_manager=_FakeRiskManager())
    service.config["lebprime_v3_4_0"].update(strategy)
    assert service.start()[0]
    return service


class _Logger:
    def __init__(self): self.lines = []
    def info(self, text): self.lines.append(text)
    def warning(self, text): self.lines.append(text)
    def structured(self, *args, **kwargs): pass


def _bare_connector(rule):
    connector = mt5_connector.MT5Connector.__new__(mt5_connector.MT5Connector)
    connector.mt5_config = {"server_time_rule": rule}
    connector.logger = _Logger()
    connector.server_time_offset_seconds = 0
    return connector


def test_broker_offset_follows_new_york_plus_seven_not_the_newest_bar(monkeypatch):
    connector = _bare_connector("ny_plus_7")
    winter = datetime(2026, 12, 1, 22, 40, tzinfo=timezone.utc)  # market closed: newest bar ~40 min old
    monkeypatch.setattr(mt5_connector, "utc_now", lambda: winter)
    stale_bar = int(datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc).timestamp())  # 21:59 UTC in server time
    assert connector._update_server_time_offset(stale_bar) == 2 * 3600
    assert connector._rule_server_offset_seconds(datetime(2026, 7, 1, 12, tzinfo=timezone.utc)) == 3 * 3600


def test_auto_rule_keeps_the_legacy_guess(monkeypatch):
    connector = _bare_connector("auto")
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(mt5_connector, "utc_now", lambda: now)
    assert connector._update_server_time_offset(int(now.timestamp()) + 2 * 3600) == 2 * 3600


def test_shifted_frame_is_refused_instead_of_replaying_old_candles(tmp_path, monkeypatch):
    import services.lebprime_live.service as svc
    from services.indicator_lab.models import Candle
    now = datetime(2026, 12, 1, 22, 40, tzinfo=timezone.utc)
    monkeypatch.setattr(svc, "_utc_now", lambda: now)
    service = _service(tmp_path)
    context = service.contexts["XAUUSD-M1"]
    context.bootstrapped = True
    context.last_closed_candle = "2026-12-01T21:58:00+00:00"
    context.engine._bars.append(Candle(index=0, timestamp=context.last_closed_candle, open=10, high=11, low=9, close=10.5,
                                       tick_volume=1, spread=1, real_volume=0))
    real = pd.date_range("2026-12-01T20:00", "2026-12-01T21:58", freq="1min", tz="UTC")
    prices = pd.Series(range(len(real)), dtype=float)
    frame = pd.DataFrame({"time": real, "open": prices, "high": prices + 1, "low": prices - 1, "close": prices})
    frame.loc[frame.time == real[-1], ["open", "high", "low", "close"]] = [10, 11, 9, 10.5]
    assert service._frame_is_aligned(context, frame)
    shifted = frame.assign(time=frame.time + pd.Timedelta(hours=1))  # offset guessed 1h too small at night
    assert not service._frame_is_aligned(context, shifted)
    relabel = frame.copy()  # same label, other prices: the candles were relabelled
    relabel.loc[relabel.time == real[-1], "close"] = 99.0
    assert not service._frame_is_aligned(context, relabel)


def test_connector_exception_marks_order_rejected_not_stuck_placing(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors)
    zone = _zone("XAU-1M-B-1203-RAISE", "DEMAND", "XAUUSD", "M1", 100, 102)
    def boom(request): raise ValueError("Order blocked: SL too close")
    service.contexts["XAUUSD-M1"]  # context exists
    connectors["XAUUSD"].precheck_order = boom
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    statuses = {row["broker_status"] for row in service.repository.broker_entries_for_zone(zone.engine_zone_id)}
    assert "PLACING" not in statuses and "REJECTED_BY_BROKER" in statuses


def test_minimum_stop_by_symbol_skips_cleanly(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, min_sl_by_symbol={"XAUUSD": 50.0})
    zone = _zone("XAU-1M-B-1203-TIGHT", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    assert connectors["XAUUSD"].sent == []
    rows = service.repository.broker_entries_for_zone(zone.engine_zone_id)
    assert rows and all(str(row["failure_reason"]).startswith("SL_BELOW_MIN") for row in rows)


def test_rollover_and_weekend_windows_follow_new_york_time(tmp_path):
    service = _service(tmp_path)
    service.config["lebprime_v3_4_0"]["rollover_guard"] = {"enabled": True}
    assert service._rollover_reason(datetime(2026, 12, 2, 22, 0, tzinfo=timezone.utc)) == "ROLLOVER_GUARD"   # 17:00 NY
    assert service._rollover_reason(datetime(2026, 12, 2, 23, 30, tzinfo=timezone.utc)) is None
    assert service._rollover_reason(datetime(2026, 7, 1, 21, 0, tzinfo=timezone.utc)) == "ROLLOVER_GUARD"    # summer: 17:00 NY
    assert service._rollover_reason(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)) == "WEEKEND_GUARD"    # Saturday
    assert service._rollover_reason(datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc)) is None             # Sunday after reopen


def test_side_filter_and_trade_hours_block_new_orders(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, sides_by_symbol={"US30": "BUY"}, trade_hours_utc={"start": 7, "end": 21})
    sell = _zone("US30-1M-S-1203-SELL", "SUPPLY", "US30", "M1", 100, 102)
    assert service._new_order_block_reason(service.contexts["US30-M1"], sell, datetime(2026, 12, 3, 12, tzinfo=timezone.utc)) == "SIDE_DISABLED:SELL"
    buy = _zone("US30-1M-B-1203-BUY", "DEMAND", "US30", "M1", 100, 102)
    assert service._new_order_block_reason(service.contexts["US30-M1"], buy, datetime(2026, 12, 3, 12, tzinfo=timezone.utc)) is None
    assert service._new_order_block_reason(service.contexts["US30-M1"], buy, datetime(2026, 12, 3, 3, tzinfo=timezone.utc)) == "OUTSIDE_TRADE_HOURS"


def _deal(position, profit, when, entry=1):
    return SimpleNamespace(position_id=position, profit=profit, commission=0.0, swap=0.0, fee=0.0, entry=entry,
                           time=int(when.timestamp()) + 2 * 3600, comment="", order=0, ticket=position * 10 + entry)


def test_risk_guard_blocks_after_daily_loss_and_loss_streak(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, risk_limits={"daily_loss_pct": 5, "max_consecutive_losses": 3, "loss_streak_pause_minutes": 120})
    now = datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)
    connector = connectors["XAUUSD"]
    connector.server_time_offset_seconds = 2 * 3600
    connector.deals = [_deal(i, -200.0, datetime(2026, 12, 3, 10 + i, tzinfo=timezone.utc)) for i in range(1, 4)]
    service._refresh_risk_guard(now)
    assert service.risk_guard["blocked"]
    assert set(service.risk_guard["reasons"]) == {"DAILY_LOSS_LIMIT", "LOSS_STREAK_PAUSE"}
    assert service.risk_state["lebprime_risk"]["consecutive_losses"] == 3
    zone = _zone("XAU-1M-B-1203-RISK", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    assert connector.sent == []
    connector.deals.append(_deal(9, 900.0, datetime(2026, 12, 3, 14, tzinfo=timezone.utc)))
    service._refresh_risk_guard(now)
    assert service.risk_guard["reasons"] == ["LOSS_STREAK_PAUSE"]   # the 2 h pause (from 13:00) runs its full time
    service._refresh_risk_guard(datetime(2026, 12, 3, 15, 1, tzinfo=timezone.utc))
    assert not service.risk_guard["blocked"]


def test_pending_orders_expire_and_are_cancelled_in_the_rollover(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, max_pending_minutes=240)
    zone = _zone("XAU-1M-B-1203-AGE", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    rows = service.repository.broker_entries_for_zone(zone.engine_zone_id)
    assert rows and all(row["broker_status"] == "PENDING" for row in rows)
    placed = pd.Timestamp(rows[0]["broker_created_at"])
    service._apply_order_window_guards((placed + pd.Timedelta(minutes=241)).to_pydatetime())
    assert {row["broker_status"] for row in service.repository.broker_entries_for_zone(zone.engine_zone_id)} == {"CANCELLED"}


def test_timeframes_by_symbol_narrows_contexts(tmp_path):
    service = _service(tmp_path)
    service.config["lebprime_v3_4_0"]["timeframes_by_symbol"] = {"NAS100": ["M3"], "US30": ["M5", "M15"]}
    service.contexts = {}
    service._build_contexts()
    keys = set(service.contexts)
    assert {"NAS100-M3", "US30-M5", "US30-M15", "XAUUSD-M1", "XAUUSD-M45"} <= keys
    assert "NAS100-M1" not in keys and "US30-M1" not in keys
