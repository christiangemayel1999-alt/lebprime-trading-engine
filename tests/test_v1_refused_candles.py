"""Refused candles are repaired by reading one context's history again.

30 Dec 2026: after a server crash the bot started while MT5 still held an unfinished silver candle (29 Dec 23:01 UTC).
MT5 completed it, the prices no longer matched, and silver was refused on six timeframes for three hours until a
restart. A reload must behave like that restart: nothing from the past is sent, broker orders and trades stay."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import services.lebprime_live.service as live_service
from services.lebprime_live import LebPrimeLiveService
from tests.test_lebprime_fast_polling import START, TRAIL, _m1_walk, _ReplayConnector, _resample, _state
from tests.test_lebprime_live_v3_4_0 import _config, _FakeRiskManager, _limit_event, _zone

BOOT = 3015          # minute the bot starts at: a multiple of every timeframe, so each newest candle is the unfinished one
SYMBOLS = ["XAGUSD", "XAUUSD"]


class _Connector(_ReplayConnector):
    """MT5 stand-in: ``edit`` changes the candles of a timeframe before they are handed out."""

    edit = None
    fail = False

    def fetch_rates(self, timeframe, bars, min_rows=1):
        if self.fail:
            raise RuntimeError("MT5 bars unavailable")
        frame = super().fetch_rates(timeframe, bars, min_rows)
        return self.edit(timeframe, frame.copy()) if self.edit else frame


def _start(tmp_path, monkeypatch, name="live", *, timeframes=("M1",), symbols=SYMBOLS, boot=BOOT, mode="LIVE"):
    m1 = _m1_walk(4500)
    clock = {"now": START + pd.Timedelta(minutes=boot, seconds=3)}
    monkeypatch.setattr(live_service, "_utc_now", lambda: clock["now"].to_pydatetime())
    config = _config(enabled=True, mode=mode)
    config["lebprime_v3_4_0"].update({"symbols": list(symbols), "timeframes": list(timeframes), "bars_to_fetch": 1200})
    config["lebprime_v3_4_0"]["parameters"].update(TRAIL)
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / f"{name}.db", risk_manager=_FakeRiskManager(), risk_state={},
                                  connector_factory=lambda m: connectors.setdefault(m.logical_symbol, _Connector(m, m1, clock)))
    log = []
    service._log = lambda kind, payload, level="INFO": log.append((kind, payload, level))
    return SimpleNamespace(service=service, connectors=connectors, clock=clock, log=log, m1=m1)


def _scan(run, minutes=0.25, **kwargs):
    run.clock["now"] += pd.Timedelta(minutes=minutes)
    run.service.scan_once(run.clock["now"].to_pydatetime(), **kwargs)


def _kinds(run, kind):
    return [payload for name, payload, _ in run.log if name == kind]


def _unfinished_last_candle(frame):
    """What MT5 held right after the crash: the newest candle has only its first ticks."""
    last = frame.index[-1]
    frame.loc[last, ["high", "low", "close"]] = [frame.at[last, "open"] + 0.01, frame.at[last, "open"] - 0.01, frame.at[last, "open"]]
    return frame


def _boot_on_an_unfinished_silver_candle(run):
    silver = run.service._connector("XAGUSD")
    silver.edit = lambda timeframe, frame: _unfinished_last_candle(frame)
    _scan(run, 0)
    silver.edit = None   # MT5 has finished loading: the real candle, and the later ones
    return silver


def test_silver_30_dec_heals_itself_and_equals_a_fresh_start(tmp_path, monkeypatch):
    frames = ("M1", "M5", "M15", "M45")
    run = _start(tmp_path, monkeypatch, timeframes=frames)
    _boot_on_an_unfinished_silver_candle(run)
    broken = {key: context.last_closed_candle for key, context in run.service.contexts.items()}
    run.clock["now"] += pd.Timedelta(minutes=60)
    for _ in range(12):
        _scan(run)
    reloaded = _kinds(run, "lebprime_history_reloaded")
    assert sorted(item["context"] for item in reloaded) == sorted(f"XAGUSD-{tf}" for tf in frames)
    assert all(item["changed_candles"] == [broken[item["context"]]] for item in reloaded)   # what was wrong is on record
    for timeframe in frames:
        silver, gold = run.service.contexts[f"XAGUSD-{timeframe}"], run.service.contexts[f"XAUUSD-{timeframe}"]
        assert silver.last_closed_candle == gold.last_closed_candle > broken[silver.key]
        assert silver.refusals == 0 and silver.refused_since is None
    # Same clock, same connector data, bot started now: the same engine, candle for candle, for the newest candles.
    fresh = _start(tmp_path, monkeypatch, "fresh", timeframes=frames)
    fresh.clock["now"] = run.clock["now"]
    _scan(fresh, 0)
    for timeframe in frames:
        a, b = (item.service.contexts[f"XAGUSD-{timeframe}"].engine._bars[-300:] for item in (run, fresh))
        assert [(x.timestamp, x.open, x.high, x.low, x.close) for x in a] == [(x.timestamp, x.open, x.high, x.low, x.close) for x in b]


def test_refusal_is_logged_with_both_prices_and_counted(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    _boot_on_an_unfinished_silver_candle(run)
    _scan(run, 5)
    _scan(run)
    refused = _kinds(run, "lebprime_frame_rejected")
    assert [item["in_a_row"] for item in refused] == [1, 2]
    assert refused[0]["held"] != refused[0]["mt5"]
    assert not _kinds(run, "lebprime_history_reloaded")   # not before the third identical refusal


def test_other_symbols_are_not_touched_or_slowed(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    _boot_on_an_unfinished_silver_candle(run)
    run_gold = run.service.contexts["XAUUSD-M1"].engine
    for _ in range(8):
        _scan(run, 1)
    assert _kinds(run, "lebprime_history_reloaded")
    clean = _start(tmp_path, monkeypatch, "clean")
    _scan(clean, 0)
    for _ in range(8):
        _scan(clean, 1)
    assert run.service.contexts["XAUUSD-M1"].engine is run_gold
    assert _state(run.service)["XAUUSD-M1"] == _state(clean.service)["XAUUSD-M1"]
    assert run.connectors["XAUUSD"].requests == clean.connectors["XAUUSD"].requests


def test_one_reload_per_scan(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch, timeframes=("M1", "M5", "M15"))
    _boot_on_an_unfinished_silver_candle(run)
    run.clock["now"] += pd.Timedelta(minutes=60)
    seen = 0
    for _ in range(8):
        _scan(run)
        count = len(_kinds(run, "lebprime_history_reloaded"))
        assert count - seen <= 1
        seen = count
    assert seen == 3


def test_a_mismatch_that_stays_is_refused_with_growing_waits_and_an_alert(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    silver = run.service._connector("XAGUSD")
    _scan(run, 0)
    held = run.service.contexts["XAGUSD-M1"].last_closed_candle
    engine = run.service.contexts["XAGUSD-M1"].engine

    def other_history(timeframe, frame):   # another price history altogether
        frame[["open", "high", "low", "close"]] += 3.0
        return frame
    silver.edit = other_history
    run.clock["now"] += pd.Timedelta(minutes=2)
    started = run.clock["now"]
    for _ in range(4 * 130):
        _scan(run)
    refused = _kinds(run, "lebprime_history_reload_refused")
    assert {item["reason"] for item in refused} == {"HISTORY_DIFFERS"} and refused[0]["matching"] == 0
    times = [pd.Timestamp(item["next_attempt_after"]) for item in refused]
    waits = [round((b - a).total_seconds() / 60) for a, b in zip(times, times[1:])]
    assert len(refused) == 6 and waits == [5, 15, 30, 60, 60]
    assert times[-1] > started
    context = run.service.contexts["XAGUSD-M1"]
    assert context.engine is engine and context.last_closed_candle == held          # nothing of it was taken over
    row = next(item for item in run.service.repository.status_snapshot()["contexts"] if item["context_key"] == "XAGUSD-M1")
    assert row["status"] == "ERROR" and row["last_error"].startswith("Candles refused since") and "HISTORY_DIFFERS" in row["last_error"]
    gold = next(item for item in run.service.repository.status_snapshot()["contexts"] if item["context_key"] == "XAUUSD-M1")
    assert gold["status"] == "HEALTHY"
    # The fault goes away: candles are taken again and the alert disappears by itself.
    silver.edit = None
    _scan(run)
    row = next(item for item in run.service.repository.status_snapshot()["contexts"] if item["context_key"] == "XAGUSD-M1")
    assert row["status"] == "HEALTHY" and not str(row["last_error"] or "").startswith("Candles refused")


def test_a_clock_that_is_wrong_by_an_hour_is_never_taken_over(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    silver = run.service._connector("XAGUSD")
    _scan(run, 0)

    def one_hour_early(timeframe, frame):
        frame["time"] -= pd.Timedelta(hours=1)
        return frame
    silver.edit = one_hour_early
    run.clock["now"] += pd.Timedelta(minutes=90)
    for _ in range(20):
        _scan(run)
    assert _kinds(run, "lebprime_history_reload_refused") and not _kinds(run, "lebprime_history_reloaded")
    assert {item["reason"] for item in _kinds(run, "lebprime_history_reload_refused")} == {"HISTORY_DIFFERS"}


def test_unfinished_or_future_candles_do_not_start_a_reload(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    silver = run.service._connector("XAGUSD")
    _scan(run, 0)

    def future(timeframe, frame):
        frame["time"] += pd.Timedelta(hours=1)
        return frame
    silver.edit = future
    for _ in range(20):
        _scan(run)
    assert not _kinds(run, "lebprime_history_reloaded") and not _kinds(run, "lebprime_history_reload_refused")
    row = next(item for item in run.service.repository.status_snapshot()["contexts"] if item["context_key"] == "XAGUSD-M1")
    assert "UNCLOSED_OR_FUTURE_CANDLE" in row["last_error"]     # not repaired, but visible


def test_no_reload_while_the_disputed_candle_is_the_newest_or_still_changes(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    silver = _boot_on_an_unfinished_silver_candle(run)
    for _ in range(3):
        _scan(run, 0.01)                       # no later candle yet
    assert [item["reason"] for item in _kinds(run, "lebprime_history_reload_refused")] == ["NO_NEWER_CANDLE"]
    ticks = iter(range(1, 100))
    held = pd.Timestamp(run.service.contexts["XAGUSD-M1"].last_closed_candle)

    def changing(timeframe, frame):
        frame.loc[frame["time"] == held, "high"] += next(ticks)
        return frame
    silver.edit = changing
    for _ in range(12):
        _scan(run)
    assert not _kinds(run, "lebprime_history_reloaded")
    assert run.service.contexts["XAGUSD-M1"].refusals == 1


def test_half_loaded_history_is_not_taken_over(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    silver = _boot_on_an_unfinished_silver_candle(run)
    silver.edit = lambda timeframe, frame: frame.tail(400)
    for _ in range(8):
        _scan(run, 1)
    assert _kinds(run, "lebprime_history_reload_refused")[0]["reason"] == "MT5_HISTORY_TOO_SHORT"
    assert not _kinds(run, "lebprime_history_reloaded")


def test_failed_reload_keeps_the_old_engine(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    _boot_on_an_unfinished_silver_candle(run)
    context = run.service.contexts["XAGUSD-M1"]
    before = (context.engine, context.last_closed_candle, context.event_cursor, context.candidate_cursor)
    monkeypatch.setattr(run.service, "_consume_historical_events", lambda *_: (_ for _ in ()).throw(RuntimeError("database is locked")))
    for _ in range(6):
        _scan(run, 1)
    assert "database is locked" in _kinds(run, "lebprime_history_reload_refused")[0]["reason"]
    assert (context.engine, context.last_closed_candle, context.event_cursor, context.candidate_cursor) == before
    assert context.bootstrapped


def _live_zone(run, engine_zone_ends=False):
    """A zone the live engine made and the broker holds an order for."""
    zone = _zone("XAG-1M-B-0916-LIVE1", "DEMAND", "XAGUSD", "M1", 100, 102)
    context = run.service.contexts["XAGUSD-M1"]
    context.engine._zones.append(zone)
    zone.limit_created_time = context.last_closed_candle
    event = _limit_event(zone)
    event.timestamp = context.last_closed_candle
    run.service._register_limit(context, zone, event, execute=True)
    return zone


def test_no_duplicate_or_late_order_and_waiting_order_stays(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch, boot=2000)
    silver = _boot_on_an_unfinished_silver_candle(run)
    _live_zone(run)
    assert len(silver.sent) == 1
    silver.pending[0].sl = 99.0
    ticket = str(silver.pending[0].ticket)
    run.clock["now"] += pd.Timedelta(hours=6)      # plenty of new zones form while silver is refused
    zones_before = len(run.service.contexts["XAGUSD-M1"].engine.zones())
    for _ in range(4):
        _scan(run)
    assert len(_kinds(run, "lebprime_history_reloaded")) == 1
    context = run.service.contexts["XAGUSD-M1"]
    past = [zone for zone in context.engine.zones()]
    assert past and zones_before
    assert len(silver.sent) == 1 and silver.canceled == []          # nothing sent, nothing cancelled
    assert [str(item.ticket) for item in silver.pending] == [ticket]
    entry = run.service.repository.broker_entry("XAG-1M-B-0916-LIVE1", 1)
    assert entry["broker_status"] == "PENDING" and str(entry["mt5_order_ticket"]) == ticket
    statuses = {row["broker_status"] for zone in past for row in run.service.repository.broker_entries_for_zone(zone.engine_zone_id)}
    assert statuses <= {"HISTORICAL_REPLAY", "BLOCKED_PRECHECK", "NOT_PLACED"}
    for _ in range(8):                                               # and none goes out on the following scans
        _scan(run, 0.05)
    assert len(silver.sent) == 1


def test_zones_found_after_the_reload_trade_normally(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch, boot=2000)
    _boot_on_an_unfinished_silver_candle(run)
    registered = []
    original = run.service._register_limit
    monkeypatch.setattr(run.service, "_register_limit", lambda context, zone, event, **kw: registered.append((context.key, kw["historical"], event.timestamp)) or original(context, zone, event, **kw))
    for _ in range(3):
        _scan(run, 1)
    assert len(_kinds(run, "lebprime_history_reloaded")) == 1
    restarted = _start(tmp_path, monkeypatch, "restarted", boot=2003)   # the same moment, but the whole bot restarted
    _scan(restarted, 0)
    assert _state(run.service)["XAGUSD-M1"] == _state(restarted.service)["XAGUSD-M1"]
    monkeypatch.setattr(live_service, "_utc_now", lambda: run.clock["now"].to_pydatetime())
    reload_candle = pd.Timestamp(_kinds(run, "lebprime_history_reloaded")[0]["newest_candle"])
    assert all(historical for key, historical, _ in registered if key == "XAGUSD-M1")
    registered.clear()
    for _ in range(300):
        _scan(run, 1)
    silver = [(historical, pd.Timestamp(stamp)) for key, historical, stamp in registered if key == "XAGUSD-M1"]
    monkeypatch.setattr(live_service, "_utc_now", lambda: restarted.clock["now"].to_pydatetime())
    for _ in range(300):
        _scan(restarted, 1)
    assert _state(run.service)["XAGUSD-M1"] == _state(restarted.service)["XAGUSD-M1"]
    assert silver                                                    # new zones, all live
    assert all(not historical and stamp > reload_candle for historical, stamp in silver)


def test_open_trade_keeps_position_and_stop(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch)
    silver = _boot_on_an_unfinished_silver_candle(run)
    _live_zone(run)
    silver.fill(silver.pending[0].ticket, deal_ticket=9001, position_ticket=7001, price=102.0)
    position = silver.positions[0]
    position.type, position.price_open, position.sl, position.tp = 0, 102.0, 99.0, 0.0
    position.time = run.clock["now"].timestamp()
    closed, stops = [], []
    silver.close_position = lambda ticket, comment=None: closed.append(ticket) or (True, SimpleNamespace(retcode=10009))
    silver.modify_position = lambda *args, **kwargs: stops.append((args, kwargs)) or (True, SimpleNamespace(retcode=10009))
    silver.tick = SimpleNamespace(bid=101.9, ask=102.0)
    run.service._offset = lambda connector: 0
    monkeypatch.setattr(run.service, "_orphan_trail_stop", lambda *_: (None, {}))   # price has not reached the trail
    for _ in range(6):
        _scan(run, 1)
    assert len(_kinds(run, "lebprime_history_reloaded")) == 1
    assert silver.positions == [position] and position.sl == 99.0
    assert closed == [] and stops == [] and silver.partial_closes == [] and len(silver.sent) == 1
    assert run.service.repository.broker_entry("XAG-1M-B-0916-LIVE1", 1)["broker_status"] == "FILLED"


def test_refused_context_does_not_put_window_orders_back(tmp_path, monkeypatch):
    run = _start(tmp_path, monkeypatch, symbols=["XAGUSD"])
    _scan(run, 0)
    context = run.service.contexts["XAGUSD-M1"]
    restored = []
    monkeypatch.setattr(run.service, "_rollover_reason", lambda now: None)
    monkeypatch.setattr(run.service, "_trade_hours_reason", lambda now: None)
    monkeypatch.setattr(run.service, "_window_restorable", lambda entry: True)
    monkeypatch.setattr(run.service, "_execute_primary", lambda *args: restored.append(args[1].engine_zone_id))
    zone = _live_zone(run)
    restored.clear()
    run.service.repository.upsert_broker_entry(run.service._broker_entry_payload(context, zone, 1, 102.0, status="CANCELLED", eligible=True, failure_reason="WINDOW_CANCELLED:ROLLOVER_GUARD"))
    context.refused_since = run.clock["now"].to_pydatetime()
    assert run.service._restore_window_cancelled_zones(run.clock["now"].to_pydatetime()) == 0 and restored == []
    context.refused_since = None
    run.service._restore_window_cancelled_zones(run.clock["now"].to_pydatetime())
    assert zone.engine_zone_id in restored


ROOT = Path(__file__).resolve().parents[1]


def test_boot_does_not_start_the_backup_timer():
    systemd = ROOT / "deploy" / "linux" / "systemd"
    if not systemd.exists():
        pytest.skip("deploy files not shipped here")
    for unit in list(systemd.glob("*.target")) + list(systemd.glob("*.service")) + list(systemd.glob("*.timer")):
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.split("=")[0] in {"Wants", "Requires", "BindsTo", "Upholds", "Also"}:
                assert "lebprime-backup.timer" not in line, unit.name
    assert "WantedBy=timers.target" in (systemd / "lebprime-backup.timer").read_text(encoding="utf-8")   # enable = on, also after a boot


def test_dashboard_shows_refused_candles_on_the_overview():
    script = (ROOT / "dashboard" / "static" / "dashboard.js").read_text(encoding="utf-8")
    assert "refusedCandlesAlert(contexts) +" in script
    assert live_service.CANDLES_REFUSED == "Candles refused" and 'startsWith("Candles refused")' in script
