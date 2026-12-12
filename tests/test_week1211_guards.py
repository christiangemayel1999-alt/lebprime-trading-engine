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
