"""Loss limits: the losing-streak pause runs its full time; floating loss and a daily streak reset are optional."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from tests.test_v1_review_fixes import _deal, _live

UTC = timezone.utc


def _guard(tmp_path, deals, now, account=None, **limits):
    connectors = {}
    service = _live(tmp_path, connectors, risk_limits={"daily_loss_pct": 5, "max_consecutive_losses": 3, "loss_streak_pause_minutes": 120, **limits})
    connector = connectors["XAUUSD"]
    connector.server_time_offset_seconds = 2 * 3600
    connector.deals = deals
    if account:
        connector.get_account_info = lambda: SimpleNamespace(**account)
    service._refresh_risk_guard(now)
    return service.risk_guard


def _losses(day, hours, pnl=-10.0):
    return [_deal(100 * day + h, pnl, datetime(2026, 12, day, h, tzinfo=UTC)) for h in hours]


def test_a_winner_during_the_pause_does_not_end_it(tmp_path):
    deals = _losses(22, (10, 11, 12)) + [_deal(1, 50.0, datetime(2026, 12, 22, 12, 30, tzinfo=UTC))]
    assert _guard(tmp_path / "a", deals, datetime(2026, 12, 22, 13, tzinfo=UTC))["reasons"] == ["LOSS_STREAK_PAUSE"]
    after = _guard(tmp_path / "b", deals, datetime(2026, 12, 22, 14, 1, tzinfo=UTC))
    assert not after["blocked"] and after["consecutive_losses"] == 0


def test_daily_streak_reset_is_optional(tmp_path):
    deals = _losses(21, (21, 22)) + _losses(22, (1,))
    now = datetime(2026, 12, 22, 2, tzinfo=UTC)
    assert _guard(tmp_path / "a", deals, now)["blocked"]                                    # as today
    assert not _guard(tmp_path / "b", deals, now, loss_streak_daily_reset=True)["blocked"]


def test_floating_loss_counts_only_when_switched_on(tmp_path):
    deals = _losses(22, (10,), pnl=-300.0)
    now = datetime(2026, 12, 22, 14, tzinfo=UTC)
    account = {"balance": 9700.0, "equity": 9400.0}        # -3% closed, -3% open
    assert not _guard(tmp_path / "a", deals, now, account)["blocked"]                       # as today
    assert _guard(tmp_path / "b", deals, now, account, include_floating_loss=True)["reasons"] == ["DAILY_LOSS_LIMIT"]
    winning = {"balance": 9400.0, "equity": 9900.0}        # an open gain never hides a closed loss
    assert _guard(tmp_path / "c", _losses(22, (10,), pnl=-600.0), now, winning, include_floating_loss=True)["blocked"]
