"""Broker orders and positions whose zone the engine no longer manages (e.g. lost in a restart replay).

Regression for 2 Dec 2026: USTEC SELL 46619830 (zone NAS-3M-S-1201-LEB08) filled after a restart had
re-created its zone under another id. The engine trailed the twin, the real position kept its 1R stop and
gave back +12.8R."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from services.indicator_lab.models import Candle, ZoneEvent
from services.lebprime_live import LebPrimeLiveService
from tests.test_lebprime_live_v3_4_0 import _FakeConnector, _FakeRiskManager, _config, _limit_event, _zone

TRAIL = {"execution_model": "Live broker", "exit_mode": "Trail", "be_trigger_r": 0.5, "be_lock_r": 0.0,
         "trail_start_r": 1.0, "trail_mode": "Distance R", "trail_distance_r": 0.5}
FILL_TIME = datetime(2026, 9, 17, 8, 0, 20, tzinfo=timezone.utc)
NOW = datetime(2026, 9, 17, 8, 10, tzinfo=timezone.utc)


class _Connector(_FakeConnector):
    server_time_offset_seconds = 7200   # broker server = UTC+2, like OneRoyal

    def __init__(self, mapping, *, demo=True):
        super().__init__(mapping, demo=demo)
        self.modified = []
        self.closed = []

    def modify_position_sltp(self, ticket, sl, tp, comment=None):
        self.modified.append((str(ticket), sl, comment))
        return True, None

    def close_position(self, ticket, comment=None):
        self.closed.append((str(ticket), comment))
        return True, SimpleNamespace(retcode=10009)


def _setup(tmp_path, *, in_engine=False, activated=False, broker_sl=99.0, bid=103.5):
    """BUY zone: entry 101, zone SL 99 (risk 2). Filled at 101; candles since the fill reach 104."""
    config = _config(enabled=True, mode="LIVE")
    config["lebprime_v3_4_0"]["parameters"].update(TRAIL)
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / "live.db", risk_manager=_FakeRiskManager(), risk_state={},
                                  connector_factory=lambda m: connectors.setdefault(m.logical_symbol, _Connector(m)))
    assert service.start()[0]
    context = service.contexts["XAUUSD-M1"]
    zone = _zone("XAU-1M-B-0917-LEB08", "DEMAND", "XAUUSD", "M1", 100, 101)
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    connector = connectors["XAUUSD"]
    connector.fill(1001, deal_ticket=2001, position_ticket=1001, price=101.0)
    position = connector.positions[0]
    position.type, position.price_open, position.sl = 0, 101.0, broker_sl
    position.time = int(FILL_TIME.timestamp()) + connector.server_time_offset_seconds   # MT5 reports server time
    connector.tick = SimpleNamespace(bid=bid, ask=bid + 0.2)
    for context_item in service.contexts.values():
        context_item.bootstrapped, context_item.status = True, "HEALTHY"
    context.engine._bars = [
        Candle(0, "2026-09-17T07:58:00+00:00", 90.0, 120.0, 80.0, 100.0),   # before the fill: must be ignored
        Candle(1, "2026-09-17T08:00:00+00:00", 101.5, 101.8, 100.9, 101.2), # fill candle
        Candle(2, "2026-09-17T08:01:00+00:00", 101.2, 104.0, 101.1, 103.8), # best 104 = +1.5R
        Candle(3, "2026-09-17T08:02:00+00:00", 103.8, 103.9, 102.9, 103.0),
    ]
    if in_engine:
        if activated:
            zone.activated_bar_index = 1
        context.engine._zones = [zone]
    return service, context, zone, connector


def test_orphaned_position_gets_the_trail_stop(tmp_path):
    service, context, zone, connector = _setup(tmp_path)
    service._manage_orphaned_broker_entries(NOW)
    # best 104 -> 104 - 0.5R = 103 (beats break-even at 101); the 07:58 candle (high 120) is before the fill
    assert connector.modified == [("1001", 103.0, "LP340-ORPHAN-TRAIL")]
    entry = service.repository.broker_entry(zone.engine_zone_id, 1)
    assert entry["failure_reason"] == "ORPHAN_MANAGED:ORPHANED_ZONE"
    connector.positions[0].sl = 103.0
    service._manage_orphaned_broker_entries(NOW)
    assert len(connector.modified) == 1          # never re-sent, never loosened


def test_orphaned_position_closed_when_trail_is_through_the_price(tmp_path):
    service, _, _, connector = _setup(tmp_path, bid=102.5)   # bid 102.5 < trail 103
    service._manage_orphaned_broker_entries(NOW)
    assert connector.closed == [("1001", "LP340-ORPHAN-TRAIL")] and connector.modified == []


def test_engine_managed_trade_is_left_to_the_engine(tmp_path):
    service, _, _, connector = _setup(tmp_path, in_engine=True, activated=True)
    service._manage_orphaned_broker_entries(NOW)
    assert connector.modified == [] and connector.closed == []


def test_fill_the_engine_never_activated_is_protected_after_grace(tmp_path):
    service, _, _, connector = _setup(tmp_path, in_engine=True, activated=False)
    service._manage_orphaned_broker_entries(datetime(2026, 9, 17, 8, 1, tzinfo=timezone.utc))   # inside 2 candles
    assert connector.modified == []
    service._manage_orphaned_broker_entries(NOW)
    assert connector.modified == [("1001", 103.0, "LP340-ORPHAN-TRAIL")]


def test_unhealthy_context_is_not_touched(tmp_path):
    service, context, _, connector = _setup(tmp_path)
    context.status = "ERROR"
    service._manage_orphaned_broker_entries(NOW)
    assert connector.modified == [] and connector.closed == []


def _pending_setup(tmp_path):
    config = _config(enabled=True, mode="LIVE")
    config["lebprime_v3_4_0"]["parameters"].update({**TRAIL, "zone_window_bars": 500})
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / "live.db", risk_manager=_FakeRiskManager(), risk_state={},
                                  connector_factory=lambda m: connectors.setdefault(m.logical_symbol, _Connector(m)))
    assert service.start()[0]
    context = service.contexts["XAUUSD-M1"]
    zones = {
        "orphan": _zone("XAU-1M-B-0917-LEB08", "DEMAND", "XAUUSD", "M1", 100, 101),
        "nostop": _zone("XAU-1M-B-0917-LEB10", "DEMAND", "XAUUSD", "M1", 90, 91),
        "owned": _zone("XAU-1M-S-0917-LEB09", "SUPPLY", "XAUUSD", "M1", 120, 121),
        "ended": _zone("XAU-1M-S-0917-LEB11", "SUPPLY", "XAUUSD", "M1", 130, 131),
    }
    for zone in zones.values():
        service._register_limit(context, zone, _limit_event(zone), execute=True)
    connector = connectors["XAUUSD"]
    for order in connector.pending:
        order.sl = 0.0 if order.comment == service.repository.broker_entry(zones["nostop"].engine_zone_id, 1)["comment"] else 99.0
    zones["ended"].terminal_state = "EXPIRED"
    context.engine._zones = [zones["owned"], zones["ended"]]
    for item in service.contexts.values():
        item.bootstrapped, item.status = True, "HEALTHY"
    ticket = lambda key: str(service.repository.broker_entry(zones[key].engine_zone_id, 1)["mt5_order_ticket"])
    return service, connector, zones, ticket


def test_valid_orphaned_pending_order_is_kept_and_protected_on_fill(tmp_path):
    service, connector, zones, ticket = _pending_setup(tmp_path)
    service._manage_orphaned_broker_entries(NOW)            # 5 min after the limit; window 500 x M1
    # kept: the orphan with its stop and the engine-owned one; cancelled: no stop, and the zone the engine expired
    assert sorted(connector.canceled) == sorted([ticket("nostop"), ticket("ended")])
    assert service.repository.broker_entry(zones["orphan"].engine_zone_id, 1)["failure_reason"] == "ORPHAN_PENDING_KEPT"
    assert service.repository.broker_entry(zones["owned"].engine_zone_id, 1)["broker_status"] == "PENDING"


def test_orphaned_pending_order_older_than_the_zone_window_is_cancelled(tmp_path):
    service, connector, zones, ticket = _pending_setup(tmp_path)
    service._manage_orphaned_broker_entries(datetime(2026, 9, 17, 16, 30, tzinfo=timezone.utc))   # > 500 min old
    assert ticket("orphan") in connector.canceled
    assert service.repository.broker_entry(zones["orphan"].engine_zone_id, 1)["broker_status"] == "CANCELLED"
    assert ticket("owned") not in connector.canceled


def test_engine_stop_move_never_loosens_the_broker_stop(tmp_path):
    service, context, zone, connector = _setup(tmp_path, broker_sl=103.0)
    service.repository.set_zone_execution_status(zone.engine_zone_id, "ACTIVE", NOW.isoformat())
    service._track_lifecycle(context, zone, ZoneEvent(zone.engine_zone_id, 9, NOW.isoformat(), "STOP_MOVED", price=102.0), execute=True)
    assert connector.modified == []
    service._track_lifecycle(context, zone, ZoneEvent(zone.engine_zone_id, 10, NOW.isoformat(), "STOP_MOVED", price=103.5), execute=True)
    assert connector.modified == [("1001", 103.5, "LP340-TRAIL")]
