"""Waiting orders follow the balance (lebprime_v3_4_0.pending_resize).

Christian (23 Dec 2026): ten orders sized on a $1,000 balance must not keep that lot when three losses take the
account to $500. A resting order whose lot is more than tolerance_pct above the lot the current balance gives is
cancelled and re-placed at once by the restore loop, sized on the current balance.
SUPPLY zones 120-122 + 10 i: entry 120 + 10 i, SL 123 + 10 i; the price is ~110.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from services.lebprime_live.service import WINDOW_CANCEL_PREFIX
from tests.test_lebprime_live_v3_4_0 import _zone
from tests.test_lebprime_risk_cap import _Risk, _live, _place

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 23, 15, 1, tzinfo=timezone.utc)


class _BalanceRisk(_Risk):
    """1 lot per $1,000 of balance, rounded down to 0.01; below 0.01 the broker minimum is refused."""

    def calculate_position_size(self, account, *args, **kwargs):
        self.adjustments.append(kwargs["risk_adjustment"])
        lot = int(float(account.balance) / 1000.0 * 100 + 1e-9) / 100.0
        if lot < 0.01:
            return {"valid": False, "reason_code": "volume_below_min_risk_too_high"}
        return {"valid": True, "volume": lot}


def _setup(tmp_path, n=3, **resize):
    service, connectors = _live(tmp_path, {"enabled": False, "price_area_enabled": False})
    service.risk_manager = _BalanceRisk()
    if resize:
        service.config["lebprime_v3_4_0"]["pending_resize"] = resize
    connector = connectors["XAUUSD"]
    connector.balance = 1000.0
    context = service.contexts["XAUUSD-M1"]
    context.bootstrapped, context.status = True, "HEALTHY"
    zones = [_zone(f"XAU-1M-S-1223-R{i}", "SUPPLY", "XAUUSD", "M1", 120 + 10 * i, 122 + 10 * i) for i in range(n)]
    for zone in zones:
        context.engine._zones.append(zone)
        assert _place(service, "XAUUSD-M1", zone)["broker_status"] == "PENDING"
    assert [order.volume_initial for order in connector.pending] == [1.0] * n
    return service, connector, zones


def _history(service, connector, zones):
    for zone in zones:   # the broker keeps each cancelled order in its history under the same comment
        row = service.repository.broker_entry(zone.engine_zone_id, 1)
        connector.orders_history.append(SimpleNamespace(ticket=int(row["mt5_order_ticket"]), order=int(row["mt5_order_ticket"]), comment=row["comment"], magic=234000, state=2))


def test_orders_are_resized_after_the_balance_falls(tmp_path):
    service, connector, zones = _setup(tmp_path)
    connector.balance = 500.0
    assert service._resize_pending_to_balance(NOW) == 3
    _history(service, connector, zones)
    rows = [service.repository.broker_entry(z.engine_zone_id, 1) for z in zones]
    assert all(row["broker_status"] == "CANCELLED" and row["failure_reason"] == f"{WINDOW_CANCEL_PREFIX}RISK_RESIZE" for row in rows)
    assert service._restore_window_cancelled_zones(NOW) == 3
    assert [order.volume_initial for order in connector.pending] == [0.5, 0.5, 0.5]   # sized on $500
    assert all(service.repository.broker_entry(z.engine_zone_id, 1)["broker_status"] == "PENDING" for z in zones)
    # once resized nothing more happens (and the check is throttled to every 15 s)
    assert service._resize_pending_to_balance(LATER) == 0


def test_small_drop_inside_the_tolerance_and_a_rise_change_nothing(tmp_path):
    service, connector, zones = _setup(tmp_path)
    connector.balance = 950.0                     # target 0.95: 1.0 is within 10 %
    assert service._resize_pending_to_balance(NOW) == 0
    connector.balance = 2000.0                    # never sized up while waiting
    assert service._resize_pending_to_balance(LATER) == 0
    assert connector.canceled == []


def test_order_next_to_the_price_is_left_for_later(tmp_path):
    service, connector, zones = _setup(tmp_path, n=2)
    connector.balance = 500.0
    connector.tick = SimpleNamespace(bid=119.4, ask=119.6)   # 0.5 from the first entry < 0.3 x 3
    assert service._resize_pending_to_balance(NOW) == 1
    assert service.repository.broker_entry(zones[0].engine_zone_id, 1)["broker_status"] == "PENDING"
    assert service.repository.broker_entry(zones[1].engine_zone_id, 1)["broker_status"] == "CANCELLED"


def test_balance_too_small_for_the_minimum_lot_cancels_and_keeps_it_off(tmp_path):
    service, connector, zones = _setup(tmp_path, n=1)
    connector.balance = 5.0                       # 0.005 lot: below the broker minimum and refused
    assert service._resize_pending_to_balance(NOW) == 1
    service._restore_window_cancelled_zones(NOW)
    row = service.repository.broker_entry(zones[0].engine_zone_id, 1)
    assert row["broker_status"] != "PENDING" and connector.pending == []


def test_resize_can_be_switched_off(tmp_path):
    service, connector, zones = _setup(tmp_path, enabled=False)
    connector.balance = 500.0
    assert service._resize_pending_to_balance(NOW) == 0 and connector.canceled == []
