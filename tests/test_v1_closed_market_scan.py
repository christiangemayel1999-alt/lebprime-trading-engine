"""A closed market must not slow the scan down, and a long scan must not look like a hang.

25-27 Dec 2026: with the market closed every price request waited ~2 s for a tick that could not come, 7 symbols
between each of 42 contexts. One scan took ~300 s, the heartbeat (written at the end) went stale and the watchdog
restarted the bot 67 times."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import main as bot_main
import mt5_connector
from tests.test_lebprime_fast_polling import _stop_setup
from tests.test_v1_review_fixes import _live

UTC = timezone.utc
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)          # winter: broker clock = UTC + 2 h
OFFSET = 2 * 3600


class _Log:
    def __init__(self): self.events = []
    def info(self, *_): pass
    warning = error = info
    def structured(self, kind, payload, level="INFO"): self.events.append((kind, payload, level))


def _connector(monkeypatch, age_seconds, *, now=NOW, **mt5_config):
    connector = mt5_connector.MT5Connector({"mt5": {"symbol": "XAUUSD", "timeout": 1, **mt5_config}, "logging": {}}, _Log())
    stamp = now.timestamp() + OFFSET - age_seconds
    calls, slept = [], []
    tick = SimpleNamespace(bid=4000.0, ask=4000.2, time=int(stamp), time_msc=int(stamp * 1000))
    monkeypatch.setattr(mt5_connector, "utc_now", lambda: now)
    monkeypatch.setattr(mt5_connector.mt5, "symbol_info_tick", lambda symbol: calls.append(symbol) or tick, raising=False)
    monkeypatch.setattr(mt5_connector.time, "sleep", lambda seconds: slept.append(seconds))
    return connector, calls, slept


def test_quote_frozen_for_an_hour_is_stale(monkeypatch):
    # Broker stamps run 2 h ahead of UTC: this quote used to pass as fresh for two hours.
    connector, _, _ = _connector(monkeypatch, 3600)
    assert connector.get_tick_with_retry() == (None, "no_tick_data")


def test_normal_and_quiet_quotes_still_pass(monkeypatch):
    for age in (0.5, 30, 240):
        connector, _, _ = _connector(monkeypatch, age)
        assert connector.get_tick().bid == 4000.0


def test_long_stale_quote_is_not_retried(monkeypatch):
    connector, calls, slept = _connector(monkeypatch, 48 * 3600)
    assert connector.get_tick_with_retry()[0] is None
    assert len(calls) == 1 and slept == []


def test_closed_market_does_not_flood_the_log(monkeypatch):
    connector, _, _ = _connector(monkeypatch, 48 * 3600)
    for _ in range(50):
        connector.get_tick_with_retry()
    assert len([e for e in connector.logger.events if e[0] == "mt5_tick_fetch"]) == 1


def test_profit_lock_asks_for_no_price_without_a_position(tmp_path):
    service, _, _, connector = _stop_setup(tmp_path, profit_lock=True)
    connector.positions.clear()
    asked = []
    connector.get_tick = lambda: asked.append(1) or connector.tick
    service.manage_stops(force=True)
    assert asked == []


def test_one_symbol_without_a_quote_does_not_stop_the_risk_cap_check(tmp_path):
    connectors = {}
    service = _live(tmp_path, connectors, risk_cap={"enabled": True, "max_total_risk_pct": 3})
    logged = []
    service._log = lambda kind, payload, level="INFO": logged.append(kind)
    def no_tick(): raise RuntimeError("symbol_info_tick failed: no_tick_data")
    connectors["US30"].get_tick = no_tick
    service._enforce_risk_cap(NOW)
    assert "lebprime_risk_cap_check_failed" not in logged


def test_scan_reports_progress_after_every_context(tmp_path):
    connectors, beats = {}, []
    service = _live(tmp_path, connectors)
    service.progress_callback = lambda: beats.append(1)
    service.scan_once(datetime(2026, 9, 17, 0, 45, tzinfo=UTC))
    assert len(beats) == len(service.contexts)


def test_progress_heartbeat_is_written_and_throttled():
    written = []
    bot = SimpleNamespace(_last_progress_heartbeat=0.0, control_state=SimpleNamespace(record_runtime_snapshot=written.append))
    bot_main.TradingBot._write_progress_heartbeat(bot)
    bot_main.TradingBot._write_progress_heartbeat(bot)
    assert len(written) == 1 and written[0]["heartbeat_at"]
