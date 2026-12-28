"""Christmas 2026: weekend rule too late, terminal restarted in a closed market; old hand-closed trades stay FILLED."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.test_lebprime_live_v3_4_0 import _limit_event, _zone
from tests.test_v1_review_fixes import _live
from tests.test_watchdog_reopen import _run, watchdog  # noqa: F401 (fixture)

UTC = timezone.utc


# ------------------------------------------------------------------ calendar
def test_calendar_matches_the_known_holidays():
    from services.market_holidays import is_closed_day, is_early_close
    assert [d for d in (date(2026, 1, 1) + timedelta(days=i) for i in range(365)) if is_closed_day(d)] == [date(2026, 1, 1), date(2026, 4, 3), date(2026, 12, 25)]
    assert is_closed_day(date(2027, 1, 1)) and is_closed_day(date(2027, 3, 26)) and is_closed_day(date(2027, 12, 24))
    assert not is_closed_day(date(2021, 12, 31))                         # 1 Jan 2022 was a Saturday: Friday traded
    for day in (date(2026, 11, 26), date(2026, 11, 27), date(2026, 12, 24), date(2026, 5, 25), date(2026, 9, 7), date(2026, 7, 3)):
        assert is_early_close(day), day
    assert not is_early_close(date(2026, 12, 31)) and not is_early_close(date(2026, 12, 23))


# ------------------------------------------------------------------ weekend rule
@pytest.mark.parametrize("when, expected", [
    (datetime(2026, 12, 24, 17, 29, tzinfo=UTC), None),                  # Thu 12:29 New York
    (datetime(2026, 12, 24, 17, 30, tzinfo=UTC), "WEEKEND_GUARD"),       # Thu 12:30, gold closed 13:45
    (datetime(2026, 12, 25, 15, 0, tzinfo=UTC), "WEEKEND_GUARD"),        # Christmas Friday
    (datetime(2026, 12, 31, 21, 0, tzinfo=UTC), None),                   # Thu 16:00
    (datetime(2026, 12, 31, 21, 30, tzinfo=UTC), "WEEKEND_GUARD"),       # Thu 16:30, no session on 1 Jan
    (datetime(2027, 1, 1, 12, 0, tzinfo=UTC), "WEEKEND_GUARD"),
    (datetime(2027, 1, 3, 23, 15, tzinfo=UTC), None),                    # Sun 18:15
    (datetime(2026, 11, 26, 18, 30, tzinfo=UTC), None),                  # Thanksgiving is not the weekend
    (datetime(2026, 11, 27, 17, 30, tzinfo=UTC), "WEEKEND_GUARD"),       # the Friday after closes early
    (datetime(2026, 12, 11, 17, 30, tzinfo=UTC), None),                  # a normal Friday is unchanged
    (datetime(2026, 12, 11, 21, 30, tzinfo=UTC), "WEEKEND_GUARD"),
])
def test_weekend_starts_before_the_last_close_of_the_week(tmp_path, when, expected):
    service = _live(tmp_path, {}, rollover_guard={"enabled": True})
    assert service._rollover_reason(when) == expected


def test_open_trade_is_closed_and_order_pulled_before_christmas(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True})
    xau = connectors["XAUUSD"]
    xau.positions.append(SimpleNamespace(ticket=50351394, symbol="XAUUSD", magic=234567, type=1, volume=0.06, price_open=3635.82, sl=3642.18))
    closed = []
    xau.close_position = lambda ticket, comment=None: (closed.append((ticket, comment)) or True, SimpleNamespace(retcode=10009))
    service._apply_order_window_guards(datetime(2026, 12, 24, 17, 0, tzinfo=UTC))
    assert closed == []
    service._apply_order_window_guards(datetime(2026, 12, 24, 17, 31, tzinfo=UTC))
    assert closed == [(50351394, "LP340-WEEKEND")]


def test_holiday_calendar_can_be_switched_off(tmp_path):
    service = _live(tmp_path, {}, rollover_guard={"enabled": True, "us_holidays": False})
    assert service._rollover_reason(datetime(2026, 12, 24, 17, 31, tzinfo=UTC)) is None
    assert service._rollover_reason(datetime(2026, 12, 25, 21, 30, tzinfo=UTC)) == "WEEKEND_GUARD"


# ------------------------------------------------------------------ watchdog
def test_terminal_is_not_restarted_over_christmas(watchdog):  # noqa: F811
    module, clock, health, restarts = watchdog
    state, when = {}, datetime(2026, 12, 24, 18, 44, tzinfo=UTC)          # last gold quote
    while when < datetime(2026, 12, 27, 23, 3, tzinfo=UTC):
        _run(module, state, clock, health, when, 1)
        when += timedelta(minutes=3)
    assert restarts == []


def test_one_restart_only_while_the_same_quote_stays(watchdog, monkeypatch):  # noqa: F811
    module, clock, health, restarts = watchdog
    monkeypatch.setattr(module, "restart", lambda state, unit, reason, min_interval=600: restarts.append(unit) or True)
    alerts = []
    monkeypatch.setattr(module, "alert", lambda state, key, text, **kwargs: alerts.append(text))
    state, start = {}, datetime(2026, 12, 8, 10, 0, tzinfo=UTC)           # a closure that is in no calendar
    for minute in range(0, 240, 2):
        _run(module, state, clock, health, start + timedelta(minutes=minute), 7)
    assert len(restarts) == 1 and "market is probably closed" in alerts[-1]
    _run(module, state, clock, health, start + timedelta(minutes=241), 8)  # quotes are back
    for minute in range(242, 252, 2):
        _run(module, state, clock, health, start + timedelta(minutes=minute), 8)   # and freeze again
    assert len(restarts) == 2


def test_skipped_restart_does_not_count_as_tried(watchdog, monkeypatch):  # noqa: F811
    module, clock, health, _ = watchdog
    answers, calls = [False, True, True], []
    monkeypatch.setattr(module, "restart", lambda *args, **kwargs: calls.append(1) or answers[len(calls) - 1])
    state, start = {}, datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    for minute in range(0, 20, 2):
        _run(module, state, clock, health, start + timedelta(minutes=minute), 7)
    assert len(calls) == 2


# ------------------------------------------------------------------ trades closed by hand more than 30 days ago
def _old_filled(tmp_path, *, exit_deal=True):
    connectors = {}
    service = _live(tmp_path, connectors)
    connector = connectors["XAUUSD"]
    zone = _zone("XAU-1M-B-1127-OLD", "DEMAND", "XAUUSD", "M1", 100, 102)
    service._register_limit(service.contexts["XAUUSD-M1"], zone, _limit_event(zone), execute=True)
    now = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
    filled = datetime(2026, 11, 27, 16, 46, tzinfo=UTC)
    row = service.repository.broker_entry(zone.engine_zone_id, 1)
    row.update({"broker_status": "FILLED", "mt5_position_ticket": "46184181", "broker_filled_at": filled.isoformat()})
    service.repository.upsert_broker_entry(row)
    connector.pending, connector.orders_history, connector.positions = [], [], []
    stamp = int(filled.timestamp())
    deals = [SimpleNamespace(ticket=1, order=int(row["mt5_order_ticket"]), position_id=46184181, comment=row["comment"], entry=0, price=102.0, volume=0.2, time=stamp)]
    if exit_deal:
        deals.append(SimpleNamespace(ticket=2, order=9, position_id=46184181, comment="", entry=1, price=110.0, volume=0.2, time=stamp + 11700))
    asked = []

    def history(lookback_days=30):
        asked.append(lookback_days)
        since = (now - timedelta(days=lookback_days)).timestamp()
        return [deal for deal in deals if deal.time >= since]

    connector.get_bot_deal_history = history
    return service, zone, now, asked


def test_old_trade_closed_by_hand_is_closed_from_its_exit_deal(tmp_path):
    service, zone, now, asked = _old_filled(tmp_path)
    service._reconcile_broker_execution(now)
    row = service.repository.broker_entry(zone.engine_zone_id, 1)
    assert row["broker_status"] == "CLOSED" and str(row["broker_closed_at"]).startswith("2026-11-27")
    service._reconcile_broker_execution(now + timedelta(hours=2))
    assert max(asked) <= 35 and sum(days > 30 for days in asked) == 1     # not asked again once closed


def test_old_trade_without_an_exit_deal_is_left_alone_and_asked_hourly(tmp_path):
    service, zone, now, asked = _old_filled(tmp_path, exit_deal=False)
    for minute in range(0, 60, 5):
        service._reconcile_broker_execution(now + timedelta(minutes=minute))
    assert service.repository.broker_entry(zone.engine_zone_id, 1)["broker_status"] == "FILLED"
    assert sum(days > 30 for days in asked) == 1
