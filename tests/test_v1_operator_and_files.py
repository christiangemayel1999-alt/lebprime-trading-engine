"""Manual close on every symbol, the control file, temporary files, and the watchdog's failed-service restart."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import manual_trade_service as manual
from services.control_state import ControlStateService
from tests.test_watchdog_reopen import watchdog  # noqa: F401 (fixture)
import utils


class _Mt5:
    book = [SimpleNamespace(ticket=1, symbol="XAUUSD", type=0, volume=0.1), SimpleNamespace(ticket=2, symbol="US30", type=1, volume=0.2)]
    closed: list = []

    def __init__(self, config):
        self.config, self.symbol = config, config["mt5"]["symbol"]

    def get_bot_positions(self): return [p for p in self.book if p.symbol == self.symbol]
    def get_all_bot_positions(self): return list(self.book)
    def get_position_by_ticket(self, ticket): return next((p for p in self.book if p.ticket == int(ticket)), None)
    def ensure_symbol_selected(self, symbol): return symbol == self.symbol


@pytest.fixture()
def service(monkeypatch):
    _Mt5.closed = []
    obj = manual.ManualTradeService.__new__(manual.ManualTradeService)
    config = {"mt5": {"symbol": "XAUUSD", "magic_number": 7}}
    obj.config_manager = SimpleNamespace(load_runtime=lambda: config)
    obj.audit_service = SimpleNamespace(log_action=lambda *a, **k: None)
    obj.trade_journal = SimpleNamespace(record_trade_close=lambda row: None)
    obj._connector = _Mt5
    obj._ensure_connection = lambda connector: {}
    obj._manual_comment_tag = lambda *_: "MANUAL"

    def close(connector, ticket):
        _Mt5.closed.append((connector.symbol, str(ticket)))
        return {"ok": True, "result": {}}

    obj._execution_service = lambda connector: SimpleNamespace(close_position=lambda ticket, comment: close(connector, ticket),
                                                               partial_close=lambda ticket, volume, comment: close(connector, ticket))
    return obj


def test_close_all_closes_every_symbol(service):
    answer = service.close_all_positions("operator", "telegram")
    assert answer["ok"] and _Mt5.closed == [("XAUUSD", "1"), ("US30", "2")]


def test_one_position_on_another_symbol_can_be_closed(service):
    assert service.close_position("operator", "telegram", 2)["ok"]
    assert _Mt5.closed == [("US30", "2")]


def test_unreadable_control_file_does_not_lift_a_pause(tmp_path):
    control = ControlStateService(tmp_path)
    control.update({"execution_paused": True})
    control.path.write_text("", encoding="utf-8")
    assert control.load()["execution_paused"] is True
    assert ControlStateService(tmp_path).load()["execution_paused"] is True      # also right after a restart
    control.path.unlink()
    assert ControlStateService(tmp_path).load()["execution_paused"] is False     # a new installation


def test_failed_save_leaves_no_temporary_file(tmp_path, monkeypatch):
    def full(_fd): raise OSError(28, "No space left on device")
    monkeypatch.setattr(utils.os, "fsync", full)
    with pytest.raises(OSError):
        utils.save_json_atomic(tmp_path / "state.json", {"a": 1})
    assert list(tmp_path.iterdir()) == []


def test_watchdog_restarts_a_bot_that_systemd_gave_up_on(watchdog, monkeypatch):  # noqa: F811
    module, _, _, restarts = watchdog
    status = {"lebprime-bot.service": "failed"}
    monkeypatch.setattr(module, "systemctl", lambda *a: "enabled" if a[0] == "is-enabled" else status.get(a[1], "active"))
    module.check_services({})
    assert [unit for unit, _ in restarts] == ["lebprime-bot.service"]
