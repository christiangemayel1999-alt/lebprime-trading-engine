"""Total-risk cap and one order per price area (lebprime_v3_4_0.risk_cap)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.lebprime_live import exposure as rules
from services.lebprime_live.service import WINDOW_CANCEL_PREFIX
from tests.test_lebprime_live_v3_4_0 import _FakeConnector, _FakeRiskManager, _config, _limit_event, _service, _zone
from services.lebprime_live import LebPrimeLiveService

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------- pure rules
def _exp(kind, side, price, sl, volume=1.0, vpp=1.0, symbol="US30", ticket="1", comment=""):
    return rules.Exposure(symbol, side, kind, ticket, price, sl, volume, vpp, rules.stop_risk(side, price, sl, volume, vpp), comment)


def test_stop_risk_uses_broker_stop_and_ignores_locked_stops():
    assert rules.stop_risk("SELL", 49273.2, 49334.2, 0.5, 1.0) == pytest.approx(30.5)
    assert rules.stop_risk("BUY", 3700.0, 3690.0, 0.05, 100.0) == pytest.approx(50.0)
    assert rules.stop_risk("SELL", 3715.31, 3700.97, 0.05, 100.0) == 0.0  # trailed past the open price: nothing at risk
    assert rules.stop_risk("BUY", 3700.0, 0.0, 0.05, 100.0) == 0.0


def test_side_of_positions_and_orders():
    assert rules.side_of("POSITION", 0) == "BUY" and rules.side_of("POSITION", 1) == "SELL"
    assert [rules.side_of("PENDING", t) for t in (2, 3, 4, 5)] == ["BUY", "SELL", "BUY", "SELL"]


def test_value_per_price_from_tick_value_and_size():
    assert rules.value_per_price({"trade_tick_size": 0.01, "trade_tick_value": 1.0}) == pytest.approx(100.0)  # gold
    assert rules.value_per_price({"trade_tick_size": 0.1, "trade_tick_value": 0.1}) == pytest.approx(1.0)    # US30


def test_cap_allows_until_the_cap():
    book = [_exp("PENDING", "SELL", 100, 130, ticket=str(i)) for i in range(4)]  # 4 x 30 = 120
    ok, after, cap = rules.cap_allows(book, 30, balance=1000, max_total_risk_pct=15)
    assert ok and after == pytest.approx(150) and cap == pytest.approx(150)
    ok, after, _ = rules.cap_allows(book, 31, balance=1000, max_total_risk_pct=15)
    assert not ok and after == pytest.approx(151)


def test_cap_cancels_furthest_pending_first_and_never_positions():
    book = [
        _exp("POSITION", "SELL", 100, 160, ticket="P"),        # 60, never cancelled
        _exp("PENDING", "SELL", 101, 131, ticket="near"),      # 30
        _exp("PENDING", "SELL", 140, 170, ticket="far"),       # 30
        _exp("PENDING", "SELL", 120, 150, ticket="mid"),       # 30
    ]
    chosen = rules.cap_cancellations(book, balance=1000, max_total_risk_pct=10, distance=lambda e: abs(e.price - 100))
    assert [e.ticket for e in chosen] == ["far", "mid"]  # 150 -> 120 -> 90 <= cap 100
    chosen = rules.cap_cancellations(book, balance=1000, max_total_risk_pct=12, distance=lambda e: abs(e.price - 100))
    assert [e.ticket for e in chosen] == ["far"]  # 150 -> 120 <= cap 120
    assert rules.cap_cancellations(book, balance=1000, max_total_risk_pct=15, distance=lambda e: 0) == []


def test_price_area_conflict_same_symbol_side_within_width_only():
    book = [_exp("PENDING", "SELL", 49273.2, 49334.2, ticket="A"), _exp("PENDING", "SELL", 49209.7, 49282.7, ticket="B"),
            _exp("PENDING", "BUY", 49280.0, 49200.0, ticket="buy"), _exp("PENDING", "SELL", 49282.0, 49330.0, symbol="USTEC", ticket="other")]
    assert rules.price_area_conflict("US30", "SELL", 49282.7, 30.0, book).ticket == "A"
    assert rules.price_area_conflict("US30", "SELL", 49245.0, 30.0, book).ticket == "A"   # A 28.2 away, B 35.3 (outside)
    assert rules.price_area_conflict("US30", "SELL", 49240.0, 40.0, book).ticket == "B"   # both inside: the nearest
    assert rules.price_area_conflict("US30", "SELL", 49150.0, 30.0, book) is None
    assert rules.price_area_conflict("US30", "BUY", 49100.0, 30.0, book) is None
    assert rules.price_area_conflict("US30", "SELL", 49282.7, 0.0, book) is None


def test_price_area_ignores_the_zones_own_orders():
    book = [_exp("PENDING", "SELL", 100.0, 110.0, ticket="E1", comment="LP340-ABC-ENTRY1")]
    assert rules.price_area_conflict("US30", "SELL", 101.0, 5.0, book, {"LP340-ABC-ENTRY1", "LP340-ABC-ENTRY2"}) is None


# ---------------------------------------------------------------- service integration
class _BookConnector(_FakeConnector):
    """Fake broker that keeps type / price / SL / volume of every order so the exposure rules can read them."""

    balance = 1000.0

    def get_account_info(self):
        return SimpleNamespace(trade_mode=0, trade_allowed=True, balance=self.balance, equity=self.balance, margin=0, margin_free=self.balance)

    def get_symbol_spec(self, force_refresh=False):
        spec = super().get_symbol_spec(force_refresh)
        spec.update({"symbol": self.mapping.mt5_symbol, "trade_tick_size": 0.01, "trade_tick_value": 0.01})  # 1 money / price unit / lot
        return spec

    def send_order(self, request, dry_run=False):
        result = super().send_order(request, dry_run)
        order = self.pending[-1]
        order.type = request["type"]; order.sl = request["sl"]; order.symbol = request["symbol"]
        return result


class _Risk(_FakeRiskManager):
    def __init__(self, volume=1.0):
        super().__init__(); self.volume = volume

    def calculate_position_size(self, *args, **kwargs):
        self.adjustments.append(kwargs["risk_adjustment"]); return {"valid": True, "volume": self.volume}


def _live(tmp_path, risk_cap, volume=1.0):
    config = _config(enabled=True, mode="LIVE")
    config["lebprime_v3_4_0"]["risk_cap"] = risk_cap
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / "live.db", connector_factory=lambda m: connectors.setdefault(m.logical_symbol, _BookConnector(m)),
                                  risk_manager=_Risk(volume), risk_state={})
    assert service.start()[0]
    for context in service.contexts.values():
        context.engine.parameters["entry2_mode"] = "Off"; context.engine.parameters["exit_mode"] = "Trail"
    return service, connectors


def _place(service, key, zone):
    service._register_limit(service.contexts[key], zone, _limit_event(zone), execute=True)
    return service.repository.broker_entry(zone.engine_zone_id, 1)


def test_second_timeframe_order_in_the_same_area_is_skipped(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": False, "price_area_enabled": True})
    first = _zone("XAU-1M-S-1214-A", "SUPPLY", "XAUUSD", "M1", 120, 122)       # entry 120, SL 123 -> R 3
    same_area = _zone("XAU-5M-S-1214-B", "SUPPLY", "XAUUSD", "M5", 121, 123)   # entry 121: 1 away < 1R
    other_area = _zone("XAU-15M-S-1214-C", "SUPPLY", "XAUUSD", "M15", 130, 132)  # 10 away
    assert _place(service, "XAUUSD-M1", first)["broker_status"] == "PENDING"
    skipped = _place(service, "XAUUSD-M5", same_area)
    assert skipped["broker_status"] == "BLOCKED_PRECHECK" and skipped["failure_reason"] == "PRICE_AREA_TAKEN"
    assert _place(service, "XAUUSD-M15", other_area)["broker_status"] == "PENDING"
    assert len(connectors["XAUUSD"].sent) == 2
    # an order on the other side is a different area
    buy = _zone("XAU-5M-B-1214-D", "DEMAND", "XAUUSD", "M5", 105, 107)
    assert _place(service, "XAUUSD-M5", buy)["broker_status"] == "PENDING"


def test_new_order_over_the_total_risk_cap_is_skipped_and_logged(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": False, "scope": "open_and_pending"}, volume=20.0)
    # each order: broker stop 3 price units beyond the entry x 20 lots x 1 money = 60; cap 15% of 1000 = 150
    zones = [_zone(f"XAU-1M-S-1214-Z{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i) for i in range(3)]
    rows = [_place(service, "XAUUSD-M1", zone) for zone in zones]
    assert [row["broker_status"] for row in rows] == ["PENDING", "PENDING", "BLOCKED_PRECHECK"]
    assert rows[2]["failure_reason"] == "RISK_CAP"
    assert len(connectors["XAUUSD"].sent) == 2


def test_risk_counts_every_symbol(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": False, "scope": "open_and_pending"}, volume=20.0)
    assert _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-X", "SUPPLY", "XAUUSD", "M1", 120, 122))["broker_status"] == "PENDING"
    assert _place(service, "US30-M1", _zone("US30-1M-S-1214-X", "SUPPLY", "US30", "M1", 220, 222))["broker_status"] == "PENDING"
    assert _place(service, "NAS100-M1", _zone("NAS-1M-S-1214-X", "SUPPLY", "NAS100", "M1", 320, 322))["failure_reason"] == "RISK_CAP"


def test_scan_cancels_furthest_pending_orders_when_over_cap_and_restores_them_later(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 50, "price_area_enabled": False, "scope": "open_and_pending"}, volume=20.0)
    zones = [_zone(f"XAU-1M-S-1214-Z{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i) for i in range(4)]
    for zone in zones:
        assert _place(service, "XAUUSD-M1", zone)["broker_status"] == "PENDING"   # 4 x 60 = 240 <= 500
    connector = connectors["XAUUSD"]
    connector.balance = 1000.0
    service.config["lebprime_v3_4_0"]["risk_cap"]["max_total_risk_pct"] = 15   # cap 150: two must go
    assert service._enforce_risk_cap(NOW) == 2
    # price ~110: the two furthest sells (150, 140) are cancelled, the nearest stay
    cancelled = [service.repository.broker_entry(z.engine_zone_id, 1) for z in zones[2:]]
    assert all(row["broker_status"] == "CANCELLED" and row["failure_reason"] == f"{WINDOW_CANCEL_PREFIX}RISK_CAP" for row in cancelled)
    assert [service.repository.broker_entry(z.engine_zone_id, 1)["broker_status"] for z in zones[:2]] == ["PENDING", "PENDING"]
    assert service._window_restorable(cancelled[0])
    # throttled: a second check within 15 s does nothing
    assert service._enforce_risk_cap(NOW) == 0


def test_open_positions_are_never_cancelled_by_the_cap(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 1, "price_area_enabled": False})
    connector = connectors["XAUUSD"]
    connector.positions.append(SimpleNamespace(ticket=7, identifier=7, type=1, price_open=120.0, sl=200.0, volume=1.0, magic=234000, comment="x", symbol="XAUUSD"))
    assert service._enforce_risk_cap(NOW) == 0
    assert connector.canceled == []


def test_both_rules_can_be_switched_off(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": False, "price_area_enabled": False}, volume=100.0)
    for i in range(3):
        assert _place(service, "XAUUSD-M1", _zone(f"XAU-1M-S-1214-Q{i}", "SUPPLY", "XAUUSD", "M1", 120 + i * 0.1, 122 + i * 0.1))["broker_status"] == "PENDING"


def test_defaults_are_on_with_15_percent(tmp_path):
    config = _config(enabled=True, mode="LIVE")
    config["lebprime_v3_4_0"].pop("risk_cap")
    service = LebPrimeLiveService(config, tmp_path / "live.db", connector_factory=lambda m: _BookConnector(m), risk_manager=_Risk(), risk_state={})
    assert service._risk_cap_config() == {"enabled": True, "max_total_risk_pct": 15.0, "price_area_enabled": True, "price_area_r": 1.0, "scope": "open", "pending_make_room": True,
                                           "max_orders_per_side": 0, "price_area_mode": "own", "max_pending_risk_pct": 0.0}


def test_broker_unavailable_fails_closed(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": True})
    zone = _zone("XAU-1M-S-1214-F", "SUPPLY", "XAUUSD", "M1", 120, 122)
    connectors["XAUUSD"].get_pending_orders = lambda: (_ for _ in ()).throw(RuntimeError("gateway down"))
    service._find_existing_broker_evidence = lambda *a, **k: None
    row = _place(service, "XAUUSD-M1", zone)
    assert row["broker_status"] == "BLOCKED_PRECHECK" and row["failure_reason"] == "EXPOSURE_UNAVAILABLE"



# ---------------------------------------------------------------- scope "open" (default since 15 Dec): only open positions count
def test_open_scope_helpers():
    book = [_exp("POSITION", "SELL", 100, 160, ticket="P"),       # 60 open
            _exp("PENDING", "SELL", 120, 150, ticket="small"),    # 30
            _exp("PENDING", "SELL", 140, 210, ticket="big")]      # 70
    assert [e.ticket for e in rules.open_scope(book)] == ["P"]
    # cap 100: 60 open + 30 fits, 60 + 70 does not
    assert [e.ticket for e in rules.pending_over_open_cap(book, balance=1000, max_total_risk_pct=10)] == ["big"]
    assert rules.pending_over_open_cap(book, balance=1000, max_total_risk_pct=13) == []


def test_resting_orders_never_block_a_new_order(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": False}, volume=20.0)
    # each order risks 60, cap 150: under the old rule the third was refused; now none are (no position is open)
    zones = [_zone(f"XAU-1M-S-1214-O{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i) for i in range(5)]
    rows = [_place(service, "XAUUSD-M1", zone) for zone in zones]
    assert [row["broker_status"] for row in rows] == ["PENDING"] * 5
    assert service._enforce_risk_cap(NOW) == 0          # no open risk: nothing to cancel


def test_open_positions_count_and_a_too_big_new_order_is_refused(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": False}, volume=20.0)
    connector = connectors["XAUUSD"]
    connector.positions.append(SimpleNamespace(ticket=7, identifier=7, type=1, price_open=120.0, sl=124.5, volume=20.0, magic=234000, comment="x", symbol="XAUUSD"))  # 90 open
    row = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-P1", "SUPPLY", "XAUUSD", "M1", 140, 142))   # 90 + 60 = 150 <= cap
    assert row["broker_status"] == "PENDING"
    connector.positions[0].sl = 125.0                                                                     # 100 open: 160 > 150
    row = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-P2", "SUPPLY", "XAUUSD", "M1", 150, 152))
    assert row["failure_reason"] == "RISK_CAP"


def test_scan_cancels_pending_orders_that_would_breach_the_cap_if_filled(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": False}, volume=20.0)
    connector = connectors["XAUUSD"]
    zones = [_zone(f"XAU-1M-S-1214-Q{i}", "SUPPLY", "XAUUSD", "M1", 130 + 10 * i, 132 + 10 * i) for i in range(3)]
    for zone in zones:
        assert _place(service, "XAUUSD-M1", zone)["broker_status"] == "PENDING"
    # two positions open (fills elsewhere): 100 open risk, each pending adds 60 -> all three would breach 150
    connector.positions.append(SimpleNamespace(ticket=8, identifier=8, type=1, price_open=120.0, sl=125.0, volume=20.0, magic=234000, comment="y", symbol="XAUUSD"))
    assert service._enforce_risk_cap(NOW) == 3
    rows = [service.repository.broker_entry(z.engine_zone_id, 1) for z in zones]
    assert all(row["broker_status"] == "CANCELLED" and row["failure_reason"] == f"{WINDOW_CANCEL_PREFIX}RISK_CAP" for row in rows)
    assert all(service._window_restorable(row) for row in rows)       # re-placed once the position frees room
    assert connector.positions and len(connector.canceled) == 3        # the position itself is never touched


def test_trailed_position_frees_its_risk(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 15, "price_area_enabled": False}, volume=20.0)
    connectors["XAUUSD"].positions.append(SimpleNamespace(ticket=9, identifier=9, type=1, price_open=120.0, sl=119.0, volume=20.0, magic=234000, comment="z", symbol="XAUUSD"))
    rows = [_place(service, "XAUUSD-M1", _zone(f"XAU-1M-S-1214-T{i}", "SUPPLY", "XAUUSD", "M1", 130 + 10 * i, 132 + 10 * i)) for i in range(2)]
    assert [row["broker_status"] for row in rows] == ["PENDING", "PENDING"]     # stop past entry: 0 open risk


# ---------------------------------------------------------------- anti-stacking (16 Dec 2026)
def test_stacking_helpers():
    book = [_exp("POSITION", "SELL", 100, 110, ticket="P"),
            _exp("PENDING", "SELL", 105, 115, ticket="near"), _exp("PENDING", "SELL", 130, 140, ticket="far"),
            _exp("PENDING", "SELL", 120, 130, ticket="mid"), _exp("PENDING", "BUY", 90, 80, ticket="buy")]
    dist = lambda e: abs(e.price - 100)
    # 2 per side: the position keeps a slot, the nearest sell keeps the other
    assert sorted(e.ticket for e in rules.side_count_excess(book, 2, dist)) == ["far", "mid"]
    assert rules.side_count_excess(book, 0, dist) == []
    assert rules.side_count(book, "US30", "SELL") == 4 and rules.side_count(book, "US30", "SELL", {""}) == 0
    # pending risk 10 x 4 = 40; ceiling 2.5% of 1000 = 25 -> cancel the two furthest
    assert [e.ticket for e in rules.pending_risk_excess(book, 1000, 2.5, dist)] == ["far", "mid"]
    assert rules.pending_risk_excess(book, 1000, 0, dist) == []
    # an existing wide order's own area also counts
    wide = [_exp("PENDING", "SELL", 130, 141, ticket="H1")]
    assert rules.price_area_conflict("US30", "SELL", 125, 3, wide) is None
    assert rules.price_area_conflict("US30", "SELL", 125, 3, wide, other_width=lambda e: abs(e.price - e.sl)).ticket == "H1"


def test_max_orders_per_side_refuses_a_ladder(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": False, "price_area_enabled": False, "max_orders_per_side": 2})
    rows = [_place(service, "XAUUSD-M1", _zone(f"XAU-1M-S-1214-L{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i)) for i in range(3)]
    assert [row["broker_status"] for row in rows] == ["PENDING", "PENDING", "BLOCKED_PRECHECK"]
    assert rows[2]["failure_reason"] == "SIDE_LIMIT" and service._window_restorable(rows[2])
    assert _place(service, "XAUUSD-M1", _zone("XAU-1M-B-1214-L9", "DEMAND", "XAUUSD", "M1", 100, 102))["broker_status"] == "PENDING"


def test_price_area_max_mode_keeps_small_zones_out_of_a_big_zones_area(tmp_path):
    for mode, expected in (("own", "PENDING"), ("max", "BLOCKED_PRECHECK")):
        service, connectors = _live(tmp_path / mode, {"enabled": False, "price_area_enabled": True, "price_area_mode": mode})
        big = _place(service, "XAUUSD-M15", _zone("XAU-15M-S-1214-BIG", "SUPPLY", "XAUUSD", "M15", 130, 140))
        assert big["broker_status"] == "PENDING"
        small = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-SMALL", "SUPPLY", "XAUUSD", "M1", 125, 127))
        assert small["broker_status"] == expected, mode


def test_pending_risk_ceiling_refuses_new_orders(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": False, "price_area_enabled": False, "max_pending_risk_pct": 15}, volume=20.0)
    rows = [_place(service, "XAUUSD-M1", _zone(f"XAU-1M-S-1214-R{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i)) for i in range(3)]
    assert [row["broker_status"] for row in rows] == ["PENDING", "PENDING", "BLOCKED_PRECHECK"]   # 60 + 60 + 60 > 150
    assert rows[2]["failure_reason"] == "PENDING_RISK_CAP"


def test_scan_trims_a_ladder_to_the_side_limit_and_keeps_the_nearest(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": True, "max_total_risk_pct": 100, "price_area_enabled": False})
    zones = [_zone(f"XAU-1M-S-1214-T{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i) for i in range(4)]
    for zone in zones:
        assert _place(service, "XAUUSD-M1", zone)["broker_status"] == "PENDING"
    service.config["lebprime_v3_4_0"]["risk_cap"]["max_orders_per_side"] = 2
    assert service._enforce_risk_cap(NOW) == 2
    rows = [service.repository.broker_entry(z.engine_zone_id, 1) for z in zones]
    assert [row["broker_status"] for row in rows] == ["PENDING", "PENDING", "CANCELLED", "CANCELLED"]
    assert rows[3]["failure_reason"] == f"{WINDOW_CANCEL_PREFIX}SIDE_LIMIT" and service._window_restorable(rows[3])


def test_loss_limit_pulls_resting_orders_only_when_switched_on(tmp_path):
    for flag, expected in ((False, "PENDING"), (True, "CANCELLED")):
        service, connectors = _live(tmp_path / str(flag), {"enabled": False, "price_area_enabled": False})
        service.config["lebprime_v3_4_0"]["risk_limits"] = {"cancel_pending_when_blocked": flag}
        row = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-G", "SUPPLY", "XAUUSD", "M1", 120, 122))
        assert row["broker_status"] == "PENDING"
        service.risk_guard = {"blocked": True, "reasons": ["DAILY_LOSS_LIMIT"]}
        service._apply_order_window_guards(NOW)
        row = service.repository.broker_entry("XAU-1M-S-1214-G", 1)
        assert row["broker_status"] == expected, flag
        if flag:
            assert row["failure_reason"] == f"{WINDOW_CANCEL_PREFIX}RISK_GUARD" and service._window_restorable(row)


# ---------------------------------------------------------------- resting-risk ceiling that does not freeze (20 Dec 2026)
def test_distance_r_and_make_room_helpers():
    near = _exp("PENDING", "SELL", 105, 115, ticket="near")     # 0.5 stop-widths from 100
    far = _exp("PENDING", "SELL", 130, 140, ticket="far")       # 3.0
    mid = _exp("PENDING", "SELL", 120, 130, ticket="mid")       # 2.0
    assert rules.distance_r(far, 100) == pytest.approx(3.0) and rules.distance_r(far, None) == 0.0
    dist = lambda e: rules.distance_r(e, 100)
    book = [near, far, mid]                                     # 30 resting, ceiling 3% of 1000 = 30
    assert rules.pending_make_room(book, 0, 1.0, 1000, 3, dist) == []
    # a new order 1.0 stop-widths away needs 10 -> the furthest order gives way, nearer ones stay
    assert [e.ticket for e in rules.pending_make_room(book, 10, 1.0, 1000, 3, dist)] == ["far"]
    assert [e.ticket for e in rules.pending_make_room(book, 20, 1.0, 1000, 3, dist)] == ["far", "mid"]
    # a new order further away than everything resting cannot push nearer orders out
    assert rules.pending_make_room(book, 10, 5.0, 1000, 3, dist) is None
    assert rules.pending_make_room(book, 40, 0.0, 1000, 3, dist) is None


def test_near_new_order_replaces_a_stale_far_one_instead_of_freezing(tmp_path):
    for make_room, expected in ((False, ["PENDING", "PENDING", "BLOCKED_PRECHECK"]), (True, ["PENDING", "CANCELLED", "PENDING"])):
        service, connectors = _live(tmp_path / str(make_room), {"enabled": False, "price_area_enabled": False, "max_pending_risk_pct": 12,
                                                               "pending_make_room": make_room}, volume=20.0)
        connectors["XAUUSD"].tick = SimpleNamespace(bid=99.99, ask=100.01)
        stale_near = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-N1", "SUPPLY", "XAUUSD", "M1", 104, 106))   # 1.3 stop-widths away, risk 60
        stale_far = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-F1", "SUPPLY", "XAUUSD", "M1", 150, 152))    # far, 60 risk
        new = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-N2", "SUPPLY", "XAUUSD", "M1", 110, 112))          # nearer than F1
        rows = [service.repository.broker_entry(z, 1) for z in ("XAU-1M-S-1214-N1", "XAU-1M-S-1214-F1", "XAU-1M-S-1214-N2")]
        assert [row["broker_status"] for row in rows] == expected, make_room
        if make_room:
            assert rows[1]["failure_reason"] == f"{WINDOW_CANCEL_PREFIX}PENDING_RISK_CAP" and service._window_restorable(rows[1])


def test_scan_trims_resting_risk_by_stop_widths_across_symbols(tmp_path):
    service, connectors = _live(tmp_path, {"enabled": False, "price_area_enabled": False})
    connectors["XAUUSD"].tick = SimpleNamespace(bid=99.99, ask=100.01)
    gold_far = _place(service, "XAUUSD-M1", _zone("XAU-1M-S-1214-GF", "SUPPLY", "XAUUSD", "M1", 130, 132))   # 30 price, 10 widths
    us30_key = next(key for key in service.contexts if key.startswith("US30"))
    connectors["US30"].tick = SimpleNamespace(bid=99.99, ask=100.01)
    connectors["US30"].next_ticket = 5001   # MT5 tickets are unique per account
    us30_near = _place(service, us30_key, _zone("US30-1M-S-1214-UN", "SUPPLY", "US30", us30_key.split("-")[1], 140, 180))  # 40 price, ~1 width
    assert gold_far["broker_status"] == "PENDING" and us30_near["broker_status"] == "PENDING"
    service.config["lebprime_v3_4_0"]["risk_cap"]["max_pending_risk_pct"] = 4.3   # 3 + 41 resting > 43 -> one must go
    service._enforce_risk_cap(NOW)
    assert service.repository.broker_entry("XAU-1M-S-1214-GF", 1)["broker_status"] == "CANCELLED"   # further in stop-widths
    assert service.repository.broker_entry("US30-1M-S-1214-UN", 1)["broker_status"] == "PENDING"     # although further in raw price
