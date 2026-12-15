"""Week 7-11 Dec 2026 review: rollover window from 16:30 New York, positions closed before the weekend."""
from datetime import datetime, timezone
from types import SimpleNamespace

from tests.test_v1_review_fixes import _live

UTC = timezone.utc


def test_rollover_window_starts_at_1630_new_york(tmp_path):
    service = _live(tmp_path, {}, rollover_guard={"enabled": True})
    assert service._rollover_reason(datetime(2026, 12, 9, 21, 29, tzinfo=UTC)) is None             # 16:29 NY
    assert service._rollover_reason(datetime(2026, 12, 9, 21, 40, tzinfo=UTC)) == "ROLLOVER_GUARD"  # 16:40 NY (9 Dec fills)
    assert service._rollover_reason(datetime(2026, 12, 9, 23, 15, tzinfo=UTC)) is None             # 18:15 NY


def test_open_positions_are_closed_when_the_weekend_window_starts(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True})
    xau = connectors["XAUUSD"]
    xau.positions.append(SimpleNamespace(ticket=48193960, symbol="XAUUSD", magic=234567, type=1, volume=0.03, price_open=3729.19, sl=3733.9))
    closed = []
    xau.close_position = lambda ticket, comment=None: (closed.append((ticket, comment)) or True, SimpleNamespace(retcode=10009))
    service._apply_order_window_guards(datetime(2026, 12, 11, 21, 15, tzinfo=UTC))   # Fri 16:15 NY: not yet
    assert closed == []
    service._apply_order_window_guards(datetime(2026, 12, 11, 21, 31, tzinfo=UTC))   # Fri 16:31 NY
    assert closed == [(48193960, "LP340-WEEKEND")]


def test_weekend_close_can_be_switched_off(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True, "close_positions_before_weekend": False})
    xau = connectors["XAUUSD"]
    xau.positions.append(SimpleNamespace(ticket=1, symbol="XAUUSD", magic=234567, type=0, volume=0.01, price_open=1.0, sl=0.5))
    closed = []
    xau.close_position = lambda ticket, comment=None: (closed.append(ticket) or True, None)
    service._apply_order_window_guards(datetime(2026, 12, 11, 21, 31, tzinfo=UTC))
    assert closed == []


def _position(ticket=48193960):
    return SimpleNamespace(ticket=ticket, symbol="XAUUSD", magic=234567, type=1, volume=0.03, price_open=3729.19, sl=3733.9)


def test_weekend_close_is_not_sent_when_the_market_is_already_closed(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True})
    xau = connectors["XAUUSD"]
    xau.positions.append(_position())
    xau.tick = None                                     # Saturday: no live tick
    closed = []
    xau.close_position = lambda ticket, comment=None: (closed.append(ticket) or True, SimpleNamespace(retcode=10009))
    saturday = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    for minute in range(0, 10):
        service._apply_order_window_guards(saturday.replace(minute=minute))
    assert closed == []
    assert service._market_closed_wait("XAUUSD", saturday.replace(minute=5))


def test_weekend_close_refused_market_closed_backs_off(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True, "market_closed_backoff_minutes": 15})
    xau = connectors["XAUUSD"]
    xau.positions.append(_position())
    calls = []
    refused = SimpleNamespace(retcode=10018, comment="Market closed")
    xau.close_position = lambda ticket, comment=None: (calls.append(ticket) or False, refused)
    start = datetime(2026, 12, 11, 21, 31, tzinfo=UTC)
    for minute in range(31, 45):                        # every cycle for 14 minutes
        service._apply_order_window_guards(start.replace(minute=minute))
    assert calls == [48193960]                          # one attempt, then back-off
    service._apply_order_window_guards(start.replace(minute=47))
    assert calls == [48193960, 48193960]                # retried once the back-off ended


def test_pending_cancel_refused_market_closed_backs_off(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, rollover_guard={"enabled": True})
    context = next(iter(service.contexts.values()))
    xau = connectors[context.logical_symbol]
    calls = []
    xau.cancel_pending_order = lambda order_id: (calls.append(order_id) or False, SimpleNamespace(retcode=10018, comment="Market closed"))
    entry = {"idempotency_key": "k1", "zone_id": "z", "context_key": context.key, "entry_number": 1,
             "logical_symbol": context.logical_symbol, "broker_symbol": context.mt5_symbol, "side": "SELL",
             "order_type": "SELL_LIMIT", "entry_price": 3729.19, "broker_status": "PENDING", "mt5_order_ticket": "47050334",
             "historical": 0, "execution_eligible": 1, "updated_at": "2026-12-11T21:31:00+00:00"}
    zone = SimpleNamespace(engine_zone_id="z")
    first = service._cancel_broker_entry(context, zone, dict(entry), "WEEKEND_GUARD")
    assert first["skipped"] == "MARKET_CLOSED" and calls == ["47050334"]
    for _ in range(50):
        assert service._cancel_broker_entry(context, zone, dict(entry), "WEEKEND_GUARD")["skipped"] == "MARKET_CLOSED"
    assert calls == ["47050334"]                        # no cancel sent while backing off
    service._market_closed_until[context.logical_symbol] = datetime(2000, 1, 1, tzinfo=UTC)   # back-off over
    xau.cancel_pending_order = lambda order_id: (calls.append(order_id) or True, SimpleNamespace(retcode=10009))
    service._cancel_broker_entry(context, zone, dict(entry), "WEEKEND_GUARD")
    assert calls == ["47050334", "47050334"]
    assert context.logical_symbol not in service._market_closed_until
