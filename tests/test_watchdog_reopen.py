"""The watchdog must not restart the MT5 terminal at the market reopen (it did every day at 23:00 UTC).

6 Dec 2026 23:00: the reopen restart hit a pending MT5 LiveUpdate and left the V1 terminal, gateway and bot down."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def watchdog(monkeypatch, tmp_path):
    monkeypatch.setenv("LEBPRIME_WATCHDOG_STATE", str(tmp_path / "state.json"))
    loader = importlib.machinery.SourceFileLoader("lebprime_watchdog_under_test", str(ROOT / "deploy/linux/bin/lebprime-watchdog"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    clock = {"t": 0.0}
    monkeypatch.setattr(module.time, "time", lambda: clock["t"])
    restarts = []
    monkeypatch.setattr(module, "systemctl", lambda *args: "active")
    monkeypatch.setattr(module, "restart", lambda state, unit, reason, min_interval=600: restarts.append((unit, reason)))
    monkeypatch.setattr(module, "alert", lambda *args, **kwargs: None)
    health = {"ticks": {}, "terminal_connected": True}
    client = types.ModuleType("trading_bot.mt5_transport.client")
    client.GatewayMT5 = lambda call_timeout=10: types.SimpleNamespace(gateway_health=lambda: health)
    monkeypatch.setitem(sys.modules, "trading_bot.mt5_transport.client", client)
    return module, clock, health, restarts


def _run(module, state, clock, health, when, tick_msc):
    clock["t"] = when.timestamp()
    health["ticks"] = {"XAUUSD": {"time_msc": tick_msc}}
    module.check_gateway(state, when)


def test_no_restart_at_the_weekly_reopen(watchdog):
    module, clock, health, restarts = watchdog
    state = {}
    friday_close = datetime(2026, 12, 4, 21, 59, tzinfo=timezone.utc)
    _run(module, state, clock, health, friday_close, 1)                       # last Friday tick
    for hour in (22, 23):
        _run(module, state, clock, health, datetime(2026, 12, 5, hour, 0, tzinfo=timezone.utc), 1)   # Saturday, closed
    _run(module, state, clock, health, datetime(2026, 12, 6, 23, 0, 8, tzinfo=timezone.utc), 1)      # reopen, no tick yet
    assert restarts == []
    _run(module, state, clock, health, datetime(2026, 12, 6, 23, 3, tzinfo=timezone.utc), 1)         # 3 min, still quiet
    assert restarts == []


def test_no_restart_after_the_daily_break(watchdog):
    module, clock, health, restarts = watchdog
    state = {}
    _run(module, state, clock, health, datetime(2026, 12, 7, 21, 59, tzinfo=timezone.utc), 5)
    _run(module, state, clock, health, datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc), 5)        # break
    _run(module, state, clock, health, datetime(2026, 12, 7, 23, 0, 10, tzinfo=timezone.utc), 5)
    assert restarts == []


def test_a_real_freeze_while_open_still_restarts(watchdog):
    module, clock, health, restarts = watchdog
    state = {}
    _run(module, state, clock, health, datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc), 7)
    _run(module, state, clock, health, datetime(2026, 12, 7, 10, 4, tzinfo=timezone.utc), 7)
    assert restarts == []
    _run(module, state, clock, health, datetime(2026, 12, 7, 10, 6, tzinfo=timezone.utc), 7)         # frozen 6 min
    assert restarts == [("lebprime-mt5-terminal.service", "XAUUSD quotes frozen")]


def test_terminal_wrapper_waits_for_the_mt5_updater():
    script = (ROOT / "deploy/linux/bin/lebprime-mt5-terminal").read_text(encoding="utf-8")
    assert 'exec wine "$LEBPRIME_MT5_TERMINAL_PATH"' not in script
    assert 'wineserver -w' in script
    assert script.index('wine "$LEBPRIME_MT5_TERMINAL_PATH" /portable') < script.index("wineserver -w")
