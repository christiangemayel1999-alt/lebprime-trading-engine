"""Zones cancelled or skipped by the rollover / weekend window are re-placed when it ends (8 Dec 2026)."""
from datetime import datetime, timezone
from types import SimpleNamespace

from tests.test_lebprime_live_v3_4_0 import _limit_event, _zone
from tests.test_v1_review_fixes import _live

UTC = timezone.utc
IN_ROLLOVER = datetime(2026, 12, 7, 21, 45, 16, tzinfo=UTC)   # 16:45 New York
AFTER = datetime(2026, 12, 7, 23, 30, tzinfo=UTC)             # 18:30 New York


def _setup(tmp_path, zone_id="XAU-1M-B-1207-ROLL"):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True})
    context = service.contexts["XAUUSD-M1"]
    context.bootstrapped, context.status = True, "HEALTHY"
    zone = _zone(zone_id, "DEMAND", "XAUUSD", "M1", 100, 102)
    context.engine._zones.append(zone)
    return service, connectors, context, zone


def _cancelled_by_window(service, connectors, context, zone):
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    rows = _rows(service, zone)
    assert rows and all(row["broker_status"] == "PENDING" for row in rows)
    service._apply_order_window_guards(IN_ROLLOVER)
    rows = _rows(service, zone)
    assert all(row["broker_status"] == "CANCELLED" and row["failure_reason"] == "WINDOW_CANCELLED:ROLLOVER_GUARD" for row in rows)
    for row in rows:  # the broker keeps each cancelled order in its history under the same comment
        connectors["XAUUSD"].orders_history.append(SimpleNamespace(ticket=int(row["mt5_order_ticket"]), order=int(row["mt5_order_ticket"]), comment=row["comment"], magic=234000, state=2))
    return rows


def _rows(service, zone):
    return service.repository.broker_entries_for_zone(zone.engine_zone_id)


import pytest


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """Orders are placed at 20:00 UTC (15:00 New York) unless a test moves the clock."""
    import services.lebprime_live.service as svc
    monkeypatch.setattr(svc, "_utc_now", lambda: datetime(2026, 12, 7, 20, 0, tzinfo=UTC))


def test_window_cancelled_zone_is_re_placed_after_the_window(tmp_path):
    service, connectors, context, zone = _setup(tmp_path)
    old = {row["mt5_order_ticket"] for row in _cancelled_by_window(service, connectors, context, zone)}
    sent_before = len(connectors["XAUUSD"].sent)
    assert service._restore_window_cancelled_zones(IN_ROLLOVER) == 0  # still inside the window
    assert service._restore_window_cancelled_zones(AFTER) == 1
    rows = _rows(service, zone)
    assert all(row["broker_status"] == "PENDING" and row["mt5_order_ticket"] not in old for row in rows)
    assert len(connectors["XAUUSD"].sent) == 2 * sent_before
    assert service._restore_window_cancelled_zones(AFTER.replace(minute=45)) == 0  # never twice


def test_zone_skipped_inside_the_window_is_placed_after_it(tmp_path, monkeypatch):
    import services.lebprime_live.service as svc
    monkeypatch.setattr(svc, "_utc_now", lambda: IN_ROLLOVER)
    service, connectors, context, zone = _setup(tmp_path)
    service._register_limit(context, zone, _limit_event(zone), execute=True)
    rows = _rows(service, zone)
    assert rows and all(row["broker_status"] == "BLOCKED_PRECHECK" and row["failure_reason"] == "ROLLOVER_GUARD" for row in rows)
    monkeypatch.setattr(svc, "_utc_now", lambda: AFTER)
    assert service._restore_window_cancelled_zones(AFTER) == 1
    assert all(row["broker_status"] == "PENDING" for row in _rows(service, zone))


def test_touched_ended_or_filled_zones_are_not_re_placed(tmp_path):
    service, connectors, context, zone = _setup(tmp_path)
    rows = _cancelled_by_window(service, connectors, context, zone)
    sent_before = len(connectors["XAUUSD"].sent)
    zone.activated_bar_index = 9   # price reached the entry while no order rested
    assert service._restore_window_cancelled_zones(AFTER) == 0
    zone.activated_bar_index, zone.terminal_state = None, "EXPIRED"
    assert service._restore_window_cancelled_zones(AFTER) == 0
    zone.terminal_state = None
    # The cancelled order actually filled first: the broker deal under the same comment suppresses the re-send.
    for n, row in enumerate(rows):
        connectors["XAUUSD"].deals.append(SimpleNamespace(ticket=7001 + n, order=int(row["mt5_order_ticket"]), position_id=7100 + n, comment=row["comment"], price=102.0, volume=0.2))
    service._restore_window_cancelled_zones(AFTER)
    assert len(connectors["XAUUSD"].sent) == sent_before


def test_max_pending_minutes_still_applies(tmp_path):
    service, connectors, context, zone = _setup(tmp_path)
    service.config["lebprime_v3_4_0"]["max_pending_minutes"] = 60
    _cancelled_by_window(service, connectors, context, zone)
    zone.limit_created_time = "2026-12-07T21:00:00+00:00"
    assert service._restore_window_cancelled_zones(AFTER) == 0


def test_legacy_cancel_without_reason_inside_the_window_counts(tmp_path):
    service, connectors, context, zone = _setup(tmp_path)
    for row in _cancelled_by_window(service, connectors, context, zone):
        row.update({"failure_reason": None, "broker_closed_at": IN_ROLLOVER.isoformat()})
        service.repository.upsert_broker_entry(row)
    assert service._restore_window_cancelled_zones(AFTER) == 1
