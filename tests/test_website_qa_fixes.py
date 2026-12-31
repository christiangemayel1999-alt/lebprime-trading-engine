"""Website QA of 30 Dec 2026: one group of tests per finding (QA-01 .. QA-13)."""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from dashboard.routes import create_router
from services.config_manager import ConfigManager
from services.control_plane_service import ControlPlaneService
from services.control_state import ControlStateService
from services.bot_control_service import BotControlService
from services.manual_trade_service import ManualTradeService
from services.operator_service import OperatorService

ROOT = Path(__file__).resolve().parents[1]
FAKE = {"MT5_PASSWORD": "fake-mt5-pw-value", "TELEGRAM_BOT_TOKEN": "fake-tg-token-value", "TELEGRAM_CHAT_ID": "fake-chat-value", "DASHBOARD_PASSWORD": "fake-dash-value"}


class _Audit:
    def __init__(self):
        self.rows = []

    def log_action(self, *args, **kwargs):
        self.rows.append((args, kwargs))


class _Manual:
    def __init__(self):
        self.closed = 0

    def close_all_positions(self, actor, source):
        self.closed += 1
        return {"ok": True}


@pytest.fixture
def site(tmp_path, monkeypatch):
    for name, value in {**FAKE, "MT5_LOGIN": "1", "MT5_SERVER": "Fake"}.items():
        monkeypatch.setenv(name, value)
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    config["lebprime_v3_4_0"]["timeframes"] = ["M1", "M3", "M5", "M15", "M30", "M45", "H1"]  # as on the live server
    config["bot"]["trading_mode"] = "DRY_RUN"
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    manager, control, audit, manual = ConfigManager(tmp_path), ControlStateService(tmp_path), _Audit(), _Manual()
    bot = BotControlService(tmp_path, manager, control, audit)
    plane = ControlPlaneService(tmp_path, manager, control, audit, bot)
    operator = OperatorService(tmp_path, manager, audit, bot)
    operator.control_plane_service = plane
    auth = SimpleNamespace(dependency=lambda: None, public_status=lambda: {"enabled": False})
    app = FastAPI()
    app.mount("/static", __import__("fastapi.staticfiles", fromlist=["StaticFiles"]).StaticFiles(directory=ROOT / "dashboard" / "static"), name="static")
    app.include_router(create_router(
        {"config_manager": manager, "control_state": control, "control_plane": plane, "bot_control": bot, "operator_service": operator,
         "manual_trade_service": manual, "dashboard_data": SimpleNamespace(), "database": SimpleNamespace(), "audit_service": audit,
         "dashboard_auth": auth, "base_dir": tmp_path}, Jinja2Templates(directory=ROOT / "dashboard" / "templates")))
    return SimpleNamespace(web=TestClient(app, raise_server_exceptions=False), manager=manager, control=control, operator=operator, manual=manual, audit=audit, dir=tmp_path)


def _save(site, updates, **extra):
    return site.web.post("/api/config", json={"actor": "t", "reason": "t", "updates": updates, **extra})


def _leaks(text: str) -> list[str]:
    return [name for name, value in FAKE.items() if value in text]


# ------------------------------------------------------------------ QA-01 secrets stay on the server
def test_no_page_or_reply_carries_secrets(site):
    for path in ("/", "/api/config", "/api/config/export"):
        reply = site.web.get(path)
        assert reply.status_code == 200 and _leaks(reply.text) == [], path
    saved = _save(site, {"risk": {"max_lot": 1.5}})
    assert saved.status_code == 200 and _leaks(saved.text) == []
    assert _leaks((site.dir / "storage" / "config.json").read_text()) == []
    assert site.manager.load_runtime()["mt5"]["password"] == FAKE["MT5_PASSWORD"], "the server itself still needs it"
    assert site.manager.internal_view()["mt5"]["password"] == FAKE["MT5_PASSWORD"], "the worker still gets it"


def test_saving_or_importing_what_the_page_shows_never_blanks_a_saved_secret(site):
    raw = site.manager.load_raw()
    raw["dashboard"]["password"], raw["mt5"]["password"], raw["telegram"]["bot_token"] = "file-dash", "file-mt5", "file-token"
    (site.dir / "config.json").write_text(json.dumps(raw))

    def kept():
        now = site.manager.load_raw()
        return now["dashboard"]["password"], now["mt5"]["password"], now["telegram"]["bot_token"]

    exported = site.web.get("/api/config/export").text
    assert "file-" not in exported
    assert site.web.post("/api/config/import", json={"actor": "t", "config_json": exported}).status_code == 200
    assert kept() == ("file-dash", "file-mt5", "file-token")
    without = json.loads(exported)
    del without["telegram"]["bot_token"], without["dashboard"]["password"]
    assert site.web.post("/api/config/import", json={"actor": "t", "config_json": json.dumps(without)}).status_code == 200
    page = site.web.get("/api/config").json()["config"]
    reply = _save(site, {"dashboard": page["dashboard"], "telegram": {"bot_token": "", "error_alerts": False}, "mt5": {"password": None}})
    assert reply.status_code == 200 and "file-" not in reply.text
    assert kept() == ("file-dash", "file-mt5", "file-token")
    assert "file-" not in json.dumps(site.audit.rows, default=str)


# ------------------------------------------------------------------ QA-02 / QA-03 H1
def test_settings_save_with_h1_and_errors_have_a_reason(site):
    for updates in ({"risk": {"risk_percent": 0.4}}, {"dashboard": {"refresh_seconds": 6}}):
        assert site.web.post("/api/config/preview", json={"actor": "t", "reason": "t", "updates": updates}).status_code == 200
        assert _save(site, updates).status_code == 200
    assert site.web.post("/api/config/preset", json={"actor": "t", "preset_name": "SAFE_MODE"}).status_code == 200
    assert "H1" in site.manager.load_raw()["lebprime_v3_4_0"]["timeframes"]
    for path in ("/api/config", "/api/config/preview", "/api/strategies/settings", "/api/risk/update", "/api/execution/update"):
        bad = site.web.post(path, json={"actor": "t", "reason": "t", "updates": {"lebprime_v3_4_0": {"timeframes": ["M7"]}}})
        assert bad.status_code == 400 and "M7" in bad.json()["detail"], path


def test_strategy_page_has_an_h1_box_and_keeps_timeframes_it_does_not_know():
    page = (ROOT / "dashboard" / "static" / "dashboard.js").read_text(encoding="utf-8")
    boxes = json.loads(re.search(r"const LEBPRIME_TIMEFRAMES = (\[[^\]]+\])", page)[1])
    from services.lebprime_live.timeframes import TIMEFRAMES

    assert boxes == list(TIMEFRAMES)
    assert "LEBPRIME_TIMEFRAMES.map((timeframe)" in page
    assert "baseline.timeframes.filter((timeframe) => !LEBPRIME_TIMEFRAMES.includes(timeframe))" in page


# ------------------------------------------------------------------ QA-04 nonsense settings
BAD = [
    {"risk": {"risk_percent": 0}}, {"risk": {"risk_percent": True}}, {"risk": {"risk_percent": "abc"}}, {"risk": {"risk_percent": None}},
    {"risk": {"max_lot": 1e12}}, {"risk": {"min_balance": -5}}, {"risk": {"min_balance": "abc"}}, {"risk": {"min_balance": 1e12}},
    {"risk": {"max_daily_drawdown_pct": 1e12}}, {"risk": {"max_trades_per_day": 1e12}}, {"risk": {"max_open_trades": -5}}, {"risk": None},
    {"lebprime_v3_4_0": {"bars_to_fetch": -1}}, {"lebprime_v3_4_0": {"bars_to_fetch": 1_000_000_000}}, {"lebprime_v3_4_0": {"bars_to_fetch": "abc"}},
    {"lebprime_v3_4_0": {"risk_limits": {"daily_loss_pct": -5}}}, {"lebprime_v3_4_0": {"risk_limits": {"daily_loss_pct": "abc"}}},
    {"lebprime_v3_4_0": {"risk_limits": "text"}}, {"storage": {"database_path": "../../../../tmp/evil.db"}}, {"storage": {"database_path": "/tmp/evil.db"}},
    {"bot": {"trading_mode": "FOO"}}, {"made_up_section": {"a": 1}},
]


@pytest.mark.parametrize("updates", BAD, ids=[json.dumps(item)[:60] for item in BAD])
def test_nonsense_is_refused_with_a_reason_and_nothing_is_written(site, updates):
    before = (site.dir / "config.json").read_text()
    reply = _save(site, updates)
    assert reply.status_code == 400 and reply.json()["detail"]
    imported = site.manager.load_raw()
    site.manager._deep_merge(imported, copy.deepcopy(updates))
    assert site.web.post("/api/config/import", json={"actor": "t", "config_json": json.dumps(imported)}).status_code == 400
    assert (site.dir / "config.json").read_text() == before


def test_import_refuses_nan_and_text_that_is_not_settings(site):
    nan = json.dumps(site.manager.load_raw()).replace('"min_balance": 500.0', '"min_balance": NaN')
    for text in (nan, "not json", "[]", "{}"):
        assert site.web.post("/api/config/import", json={"actor": "t", "config_json": text}).status_code == 400, text[:20]


def test_a_strange_value_already_on_disk_blocks_nothing_and_is_only_reported(site):
    raw = site.manager.load_raw()
    raw["risk"]["min_balance"] = -5
    raw["old_section"] = {"x": 1}
    (site.dir / "config.json").write_text(json.dumps(raw))
    assert _save(site, {"risk": {"risk_percent": 0.4}}).status_code == 200
    assert site.manager.load_raw()["risk"]["min_balance"] == -5, "today's behaviour is kept"
    assert any("risk.min_balance" in item for item in site.manager.startup_problems())
    assert _save(site, {"risk": {"min_balance": -6}}).status_code == 400


def test_startup_check_never_raises(site):
    assert site.manager.startup_problems() == []
    (site.dir / "config.json").write_text('{"risk": "text", "symbols": 3}')
    assert isinstance(site.manager.startup_problems(), list)


# ------------------------------------------------------------------ QA-05 one bad save cannot break the site
def test_bad_types_are_refused_and_a_broken_file_can_be_repaired_by_import(site):
    good = site.web.get("/api/config/export").text
    assert _save(site, {"symbols": "text"}).status_code == 400
    assert _save(site, {"dashboard": {"stale_heartbeat_seconds": "abc"}}).status_code == 400
    assert site.web.get("/").status_code == 200
    raw = site.manager.load_raw()
    raw["symbols"] = "text"
    (site.dir / "config.json").write_text(json.dumps(raw))
    assert site.web.post("/api/config/import", json={"actor": "t", "config_json": good}).status_code == 200
    assert site.web.get("/").status_code == 200


# ------------------------------------------------------------------ QA-10 script text in settings
def test_script_text_in_a_setting_is_escaped_in_the_page(site):
    raw = site.manager.load_raw()
    raw["backtest"]["notes"] = "</script><script>alert(1)</script>"
    (site.dir / "config.json").write_text(json.dumps(raw))
    page = site.web.get("/").text
    assert "<script>alert(1)" not in page and "\\u003c/script>\\u003cscript>alert(1)" in page


# ------------------------------------------------------------------ QA-11 LIVE and close-all
def test_going_live_pauses_first_by_every_route_and_saving_while_live_does_not(site):
    def paused():
        return bool(site.control.load()["execution_paused"])

    def dry_and_resumed():
        assert site.web.post("/api/control/mode", json={"actor": "t", "trading_mode": "DRY_RUN"}).status_code == 200
        site.control.update({"execution_paused": False})

    dry_and_resumed()
    assert site.web.post("/api/control/mode", json={"actor": "t", "trading_mode": "LIVE", "confirmation_text": "LIVE"}).status_code == 200 and paused()
    dry_and_resumed()
    assert _save(site, {"bot": {"trading_mode": "LIVE"}}).status_code == 200 and paused()
    dry_and_resumed()
    imported = site.manager.load_raw()
    imported["bot"]["trading_mode"] = "LIVE"
    assert site.web.post("/api/config/import", json={"actor": "t", "config_json": json.dumps(imported)}).status_code == 200 and paused()
    site.control.update({"execution_paused": False})
    assert _save(site, {"risk": {"risk_percent": 0.4}}).status_code == 200 and not paused()
    site.operator.switch_mode("t", "LIVE", "LIVE")
    assert not paused(), "already live: nothing changes"


def test_close_all_is_blocked_outside_live(site):
    assert site.web.post("/api/control/close-all", json={"actor": "t", "enabled": True}).status_code == 403 and site.manual.closed == 0
    _save(site, {"bot": {"trading_mode": "LIVE"}})
    assert site.web.post("/api/control/close-all", json={"actor": "t", "enabled": True}).status_code == 200 and site.manual.closed == 1


# ------------------------------------------------------------------ QA-12 pending orders at the broker
def test_status_counts_broker_pending_orders_per_symbol(tmp_path):
    from services.lebprime_live.repository import LebPrimeLiveRepository

    repository = LebPrimeLiveRepository(tmp_path / "bot.db")
    for number, (symbol, status) in enumerate((("XAUUSD", "PENDING"), ("WTI", "PENDING"), ("WTI", "PLACING"), ("WTI", "FILLED"), ("US30", "CANCELLED"))):
        repository.upsert_broker_entry({"idempotency_key": str(number), "zone_id": f"z{number}", "context_key": f"{symbol}-M5", "entry_number": 1, "logical_symbol": symbol,
                                        "broker_symbol": symbol, "side": "BUY", "order_type": "LIMIT", "entry_price": 1.0, "broker_status": status,
                                        "historical": 0, "execution_eligible": 1, "updated_at": "2026-12-30"})
    status = repository.status_snapshot()
    assert status["broker_order_count"] == 3 and status["broker_pending_by_symbol"] == {"XAUUSD": 1, "WTI": 2}
    page = (ROOT / "dashboard" / "static" / "dashboard.js").read_text(encoding="utf-8")
    overview = page[page.index("function renderOverview()"):page.index("function lebprimeConfigDraft()")]
    assert 'metric("Pending orders at broker", live.broker_order_count' in overview and "live.pending_orders" not in overview
    assert "broker_pending_by_symbol" in overview


# ------------------------------------------------------------------ QA-13 trades closed by hand
def test_trades_closed_by_hand_count_in_the_history():
    now = time.time()

    def deal(position, entry, magic, profit):
        return SimpleNamespace(position_id=position, order=position * 10 + entry, entry=entry, type=entry, symbol="XAUUSD", volume=0.1, price=1.0, profit=profit,
                               commission=0.0, swap=0.0, fee=0.0, time=now - 100 + entry, time_msc=(now - 100 + entry) * 1000, comment="", magic=magic)

    raw = [deal(1, 0, 7, 0.0), deal(1, 1, 0, 164.61), deal(2, 0, 0, 0.0), deal(2, 1, 0, 5.0)]
    service = ManualTradeService.__new__(ManualTradeService)
    service.database = SimpleNamespace(_query_dataframe=lambda *_: [])
    result = service._trade_history_from({"mt5": {"magic_number": 7}}, raw, 0, 30)
    assert result["summary"]["closed_trades"] == 1 and result["summary"]["open_trades"] == 0
    assert result["trades"][0]["pnl"] == 164.61, "the owner's own position 2 stays out"
