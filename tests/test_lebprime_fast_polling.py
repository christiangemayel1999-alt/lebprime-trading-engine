"""Fast polling for the V1 LebPrime bot.

1. After a context's first (full) fetch only the newest candles are requested, and the engine ends up in exactly
   the same state as with the old full refetch every loop.
2. Trail stops are checked against the live bid/ask before they are sent: price through the stop -> close at
   market; too close -> clamped to the broker minimum stop distance and retried by the stop manager.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd

import main as bot_main
from services.indicator_lab.models import ZoneEvent
from services.lebprime_live import LebPrimeLiveService
from services.lebprime_live import service as live_service
from tests.test_lebprime_live_v3_4_0 import _FakeConnector, _FakeRiskManager, _config, _limit_event, _zone

TRAIL = {"execution_model": "Live broker", "exit_mode": "Trail", "be_trigger_r": 0.5, "be_lock_r": 0.0,
         "trail_start_r": 1.0, "trail_mode": "Distance R", "trail_distance_r": 0.5}
START = pd.Timestamp("2026-09-14T00:00:00Z")


# ---------------------------------------------------------------- replay connector (closed candles as of `now`)
def _m1_walk(bars: int, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 2000 + rng.normal(0, 1.2, bars).cumsum()
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) + rng.random(bars) * 0.8
    low = np.minimum(open_, close) - rng.random(bars) * 0.8
    times = pd.date_range(START, periods=bars, freq="1min", tz="UTC")
    return pd.DataFrame({"time": times, "open": open_.round(2), "high": high.round(2), "low": low.round(2), "close": close.round(2)})


def _resample(m1: pd.DataFrame, minutes: int) -> pd.DataFrame:
    frame = m1.set_index("time").resample(f"{minutes}min", label="left", closed="left")
    out = pd.DataFrame({"open": frame["open"].first(), "high": frame["high"].max(), "low": frame["low"].min(), "close": frame["close"].last()}).dropna()
    return out.reset_index()


class _ReplayConnector(_FakeConnector):
    def __init__(self, mapping, m1: pd.DataFrame, clock: dict, *, demo=True):
        super().__init__(mapping, demo=demo)
        self.frames = {tf: (m1 if tf == "M1" else _resample(m1, int(tf[1:]))) for tf in ("M1", "M3", "M5", "M15", "M30")}
        self.clock = clock
        self.requests: list[tuple[str, int]] = []

    def fetch_rates(self, timeframe, bars, min_rows=1):
        self.requests.append((timeframe, bars))
        minutes = int(timeframe[1:])
        frame = self.frames[timeframe]
        closed = frame[frame["time"] + pd.Timedelta(minutes=minutes) <= self.clock["now"]]
        return closed.tail(bars).reset_index(drop=True)


def _replay_service(tmp_path, name, m1, clock, *, timeframes=("M1", "M5", "M45"), bars_to_fetch=1200):
    config = _config(enabled=True, mode="DRY")
    config["lebprime_v3_4_0"].update({"symbols": ["XAUUSD"], "timeframes": list(timeframes), "bars_to_fetch": bars_to_fetch})
    config["lebprime_v3_4_0"]["parameters"].update(TRAIL)
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / f"{name}.db", risk_state={},
                                  connector_factory=lambda m: connectors.setdefault(m.logical_symbol, _ReplayConnector(m, m1, clock)))
    return service, connectors


def _state(service):
    return {
        key: (
            context.last_closed_candle,
            len(context.engine._bars),
            sorted((z.engine_zone_id, z.terminal_state, z.limit_created_bar_index) for z in context.engine.zones()),
            [(e.zone_engine_id, e.event_type, e.timestamp, e.price) for e in context.engine.events()],
        )
        for key, context in service.contexts.items()
    }


def test_after_bootstrap_only_the_newest_candles_are_requested(tmp_path):
    m1 = _m1_walk(4000)
    clock = {"now": START + pd.Timedelta(minutes=3000, seconds=2)}
    service, connectors = _replay_service(tmp_path, "inc", m1, clock)
    service.scan_once(clock["now"].to_pydatetime())
    connector = connectors["XAUUSD"]
    full = dict(connector.requests)
    assert full == {"M1": 1200, "M5": 1200, "M15": 3606}
    connector.requests.clear()
    clock["now"] += pd.Timedelta(minutes=2)
    service.scan_once(clock["now"].to_pydatetime())
    small = dict(connector.requests)
    # Candles that can have closed since the last processed candle's open, + 3 overlap:
    # M1 ceil(3m02s / 1m) = 4 -> 7; M5 ceil(7m02s / 5m) = 2 -> 5; M45 2 -> 5, fetched as 5 * 3 + 6 M15 candles.
    assert small == {"M1": 7, "M5": 5, "M15": 21}
    assert service.last_scan_bars < 40


def test_incremental_polling_gives_the_same_engine_state_as_a_full_refetch(tmp_path, monkeypatch):
    m1 = _m1_walk(4000)
    clock_a = {"now": START + pd.Timedelta(minutes=3000, seconds=2)}
    clock_b = dict(clock_a)
    fast, _ = _replay_service(tmp_path, "fast", m1, clock_a, timeframes=("M1", "M3", "M45"), bars_to_fetch=800)
    slow, _ = _replay_service(tmp_path, "slow", m1, clock_b, timeframes=("M1", "M3", "M45"), bars_to_fetch=800)
    monkeypatch.setattr(slow, "_incremental_fetch_bars", lambda *args, **kwargs: None)   # the old behaviour
    for service in (fast, slow):
        monkeypatch.setattr(service, "status_snapshot", lambda: {})
    step = 0
    while clock_a["now"] < START + pd.Timedelta(minutes=3900):
        fast.scan_once(clock_a["now"].to_pydatetime())
        slow.scan_once(clock_b["now"].to_pydatetime())
        step += 1
        # Irregular polling: mostly every 15 s, sometimes a long stall (missed candles must still be caught up).
        delta = pd.Timedelta(minutes=37) if step % 25 == 0 else pd.Timedelta(seconds=20 if step % 3 else 95)
        clock_a["now"] += delta
        clock_b["now"] = clock_a["now"]
    assert _state(fast) == _state(slow)
    assert sum(len(c.engine.events()) for c in fast.contexts.values()) > 0


def test_a_frame_without_overlap_falls_back_to_the_full_history(tmp_path):
    m1 = _m1_walk(4000)
    clock = {"now": START + pd.Timedelta(minutes=3000, seconds=2)}
    service, connectors = _replay_service(tmp_path, "gap", m1, clock, timeframes=("M1",))
    service.scan_once(clock["now"].to_pydatetime())
    connector = connectors["XAUUSD"]
    original = connector.fetch_rates

    def short_frame(timeframe, bars, min_rows=1):   # a broker that only returns the very last candle
        frame = original(timeframe, bars, min_rows)
        return frame.tail(1) if bars < 1200 else frame

    connector.fetch_rates = short_frame
    connector.requests.clear()
    clock["now"] += pd.Timedelta(minutes=5)
    service.scan_once(clock["now"].to_pydatetime())
    # last processed candle opened 6 min 2 s ago -> 7 candles can have closed since, + 3 overlap
    assert connector.requests == [("M1", 10), ("M1", 1200)]
    assert service.contexts["XAUUSD-M1"].last_closed_candle == (clock["now"].floor("min") - pd.Timedelta(minutes=1)).isoformat()


def test_weekend_gap_refetches_full_history(tmp_path):
    m1 = _m1_walk(4000)
    clock = {"now": START + pd.Timedelta(minutes=3000, seconds=2)}
    service, connectors = _replay_service(tmp_path, "wk", m1, clock, timeframes=("M1",))
    service.scan_once(clock["now"].to_pydatetime())
    connectors["XAUUSD"].requests.clear()
    clock["now"] += pd.Timedelta(days=2)   # more candles could have closed than the full fetch holds
    service.scan_once(clock["now"].to_pydatetime())
    assert connectors["XAUUSD"].requests == [("M1", 1200)]


# ---------------------------------------------------------------- stop checks against the live bid/ask
class _StopConnector(_FakeConnector):
    def __init__(self, mapping, *, demo=True):
        super().__init__(mapping, demo=demo)
        self.modified = []
        self.closed = []
        self.stops_level = 0
        self.fail_modify = False

    def get_symbol_spec(self, force_refresh=False):
        return {**super().get_symbol_spec(), "stops_level": self.stops_level, "freeze_level": 0}

    def modify_position_sltp(self, ticket, sl, tp, comment=None):
        if self.fail_modify:
            raise RuntimeError("Invalid stops")
        self.modified.append((str(ticket), sl, comment))
        for position in self.positions:
            if str(position.ticket) == str(ticket):
                position.sl = sl
        return True, None

    def close_position(self, ticket, comment=None):
        self.closed.append((str(ticket), comment))
        self.positions = [p for p in self.positions if str(p.ticket) != str(ticket)]
        return True, SimpleNamespace(retcode=10009)


def _stop_setup(tmp_path, *, side="DEMAND", bid=103.0, stops_level=0, profit_lock=False):
    """Entry 1 filled; broker SL at the zone SL. DEMAND zone 100-102 (SL 99); SUPPLY zone 100-102 (SL 103)."""
    config = _config(enabled=True, mode="LIVE")
    config["lebprime_v3_4_0"]["parameters"].update({**TRAIL, "tv_zone_parity": True, "zone_window_bars": 500})
    config["lebprime_v3_4_0"]["profit_lock"] = {"enabled": profit_lock}   # these tests isolate the trail stop path
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / "live.db", risk_manager=_FakeRiskManager(), risk_state={},
                                  connector_factory=lambda m: connectors.setdefault(m.logical_symbol, _StopConnector(m)))
    assert service.start()[0]
    context = service.contexts["XAUUSD-M1"]
    zone = _zone("XAU-1M-X-0917-STOP", side, "XAUUSD", "M1", 100, 102)
    connectors["XAUUSD"].tick = SimpleNamespace(bid=bid, ask=bid + 0.2)
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    connector = connectors["XAUUSD"]
    connector.fill(connector.pending[0].ticket, deal_ticket=2001, position_ticket=3001, price=zone.entry1)
    connector.positions[0].sl = zone.sl_price
    connector.positions[0].type = 0 if side == "DEMAND" else 1
    connector.stops_level = stops_level
    connector.tick = SimpleNamespace(bid=bid, ask=bid + 0.2)
    service._reconcile_broker_execution(datetime.now(timezone.utc))
    return service, context, zone, connector


def _move(service, context, zone, stop):
    service._track_lifecycle(context, zone, ZoneEvent(zone.engine_zone_id, 9, "2026-09-17T08:09:00+00:00", "STOP_MOVED", price=stop), execute=True)


def test_valid_stop_is_sent_unchanged(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path, bid=105.0, stops_level=50)
    _move(service, context, zone, 104.0)   # 1.00 away, broker minimum 0.50 + 1 tick
    assert connector.modified == [("3001", 104.0, "LP340-TRAIL")]
    assert service._pending_stops == {}


def test_price_through_the_new_stop_closes_at_market(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path, bid=103.4)
    _move(service, context, zone, 103.5)   # BUY: bid already below the new stop
    assert connector.closed == [("3001", "LP340-TRAIL")] and connector.modified == []
    assert service._pending_stops == {}


def test_sell_price_through_the_new_stop_closes_at_market(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path, side="SUPPLY", bid=98.0)   # ask 98.2
    _move(service, context, zone, 98.1)
    assert connector.closed == [("3001", "LP340-TRAIL")] and connector.modified == []


def test_stop_too_close_is_clamped_then_the_stop_manager_finishes_it(tmp_path, monkeypatch):
    service, context, zone, connector = _stop_setup(tmp_path, bid=104.2, stops_level=50)   # min distance 0.50
    _move(service, context, zone, 104.0)
    assert connector.modified == [("3001", 103.69, "LP340-TRAIL")]    # bid - 0.50 - 1 tick
    assert service._pending_stops["3001"]["stop"] == 104.0
    # Nothing to do while price is still too close and the clamped stop is unchanged.
    assert service.manage_stops(force=True) == [] and len(connector.modified) == 1
    # Price moves away: the stop manager sends the engine stop itself and stops watching.
    connector.tick = SimpleNamespace(bid=104.8, ask=105.0)
    actions = service.manage_stops(force=True)
    assert [a["action"] for a in actions] == ["move_stop"]
    assert connector.modified[-1] == ("3001", 104.0, "LP340-TRAIL")
    assert service._pending_stops == {}


def test_stop_manager_closes_at_market_when_price_trades_through_a_pending_stop(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path, bid=104.2, stops_level=50)
    _move(service, context, zone, 104.0)
    connector.tick = SimpleNamespace(bid=103.9, ask=104.1)
    actions = service.manage_stops(force=True)
    assert [a["action"] for a in actions] == ["close_at_market"]
    assert connector.closed == [("3001", "LP340-TRAIL")] and service._pending_stops == {}


def test_stop_manager_drops_closed_positions_and_backs_off_on_errors(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path, bid=105.0)
    connector.fail_modify = True
    _move(service, context, zone, 104.0)
    pending = service._pending_stops["3001"]
    assert pending["failures"] == 1 and pending["next_try"] > time.monotonic() + 2.5   # 1.5 s * 2
    assert service.manage_stops() == []          # not due yet
    service.manage_stops(force=True)
    assert service._pending_stops["3001"]["failures"] == 2
    connector.positions.clear()                  # closed by the broker SL meanwhile
    service.manage_stops(force=True)
    assert service._pending_stops == {}


def test_stop_manager_runs_at_most_every_interval(tmp_path):
    service, context, zone, connector = _stop_setup(tmp_path, bid=104.2, stops_level=50)
    _move(service, context, zone, 104.0)
    service._pending_stops["3001"]["next_try"] = 0.0
    calls = []
    connector.get_bot_positions = lambda: calls.append(1) or list(connector.positions)
    service._last_stop_check = 0.0
    service.manage_stops()
    service.manage_stops()   # within 1.5 s: skipped
    assert len(calls) == 1


def test_bot_sleep_keeps_the_stop_manager_running(monkeypatch):
    calls = []
    fake = SimpleNamespace(running=True, lebprime_v3_4_0=SimpleNamespace(manage_stops=lambda: calls.append(1)),
                           _log_exception=lambda *a, **k: None)
    clock = {"t": 0.0}
    monkeypatch.setattr(bot_main.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot_main.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    bot_main.TradingBot._sleep_with_stop_management(fake, 9.0)
    assert len(calls) == 6 and clock["t"] == 9.0      # every 1.5 s through the 9 s wait
