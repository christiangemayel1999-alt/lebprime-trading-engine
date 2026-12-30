"""Runtime orchestration for the explicit ``lebprime_v3_4_0`` strategy."""

from __future__ import annotations

import copy
import hashlib
import math
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Callable, Iterable

import pandas as pd

from services.market_holidays import weekend_start
from services.indicator_lab.lebprime_engine import LebPrimeEngine
from services.indicator_lab.models import Candle, ZoneEvent, ZoneRecord
from services.lebprime_live.repository import LebPrimeLiveRepository
from services.lebprime_live import exposure as exposure_rules
from services.indicator_lab.features import feature_columns

RECORDED_ZONE_KEYS = frozenset(
    [*feature_columns(), "exit_reason", "entry1_fill_price", "entry1_result_r", "entry2_fill_price", "entry2_result_r", "hard_stop_price", "tp1_partial_price"]
)
from services.lebprime_live.symbols import DEFAULT_SYMBOLS, SYMBOLS, SymbolMapping, resolve_symbol
from services.lebprime_live.timeframes import TIMEFRAMES, aggregate_m45, normalize_lebprime_timeframe


STRATEGY_NAME = "lebprime_v3_4_0"
ACCOUNT_NOT_CONFIRMED_DEMO = "ACCOUNT_NOT_CONFIRMED_DEMO"
AUDIT_EVENTS = {
    "CANDIDATE",
    "LIMIT_CREATED",
    "DUPLICATE_SUPPRESSED",
    "ENTRY1_ORDER_SENT",
    "ENTRY1_FILLED",
    "ENTRY1_ACTIVATED",
    "ENTRY2_ORDER_SENT",
    "ENTRY2_FILLED",
    "ENTRY2_ACTIVATED",
    "TP1_HIT",
    "TP2_HIT",
    "TP1_FINAL",
    "SL_HIT",
    "BE_EXIT",
    "TRAIL_EXIT",
    "EARLY_EXIT",
    "STOP_MOVED",
    "CANCELED",
    "EXPIRED",
    "ORDER_REJECTED",
    "REJECTED_BY_BROKER",
    "BLOCKED_PRECHECK",
    "RISK_BLOCKED",
}


# TradingView chart parity for LebPrime Signals v3.4.0 (see _parameters).
V340_CHART_DEFAULTS = {"tv_zone_parity": True, "zone_window_bars": 500}
# VSS3 pieces on the V1 LebPrime zones (engine parameters, see the "VSS3 pieces" group). On by default for the
# V1 bot; any of them can be switched off in lebprime_v3_4_0.parameters (an explicit value always wins).
# All five off = the plain LebPrime V1 behaviour.
VSS3_LIVE_DEFAULTS = {
    "vss3_far_edge_sl": True,        # stop at the zone's far edge + VSS3 buffer (gold $2, US30/NAS 20 points)
    "vss3_width_clamp_atr": 1.0,     # order zone no wider than 1 x ATR(20)
    "vss3_min_zone_age_bars": 10,    # LIMIT only once the zone is 10 candles old
    "vss3_type_b_zones": True,       # extra "first of 4" zones
    "vss3_flips": True,              # flip a zone after its trade is stopped at the first stop
}
WINDOW_WARMUP_BARS = 300

# Fast polling: after a context's first (full) fetch only the newest candles are requested. The request covers
# every candle that can have closed since the last processed one plus this many already-processed candles, so
# the frame always overlaps what the engine has; without that overlap the full history is fetched again.
INCREMENTAL_OVERLAP_BARS = 3
# Stop manager: trail stops the broker could not take as asked (too close to price, a failed send) are retried
# against the live bid/ask this often, between scans and between contexts of a scan.
STOP_MANAGER_INTERVAL_SECONDS = 1.5
STOP_MANAGER_MAX_BACKOFF_SECONDS = 30.0
# Profit lock (Christian, 8 Dec 2026: a trade that was in profit must never close at a loss and must not give back
# most of its peak). Once a position has been +trigger_r in profit, its broker SL is kept at keep_fraction of the
# best profit seen, measured from the broker fill and checked against the live bid/ask every ~1.5 s, independently
# of the engine's candle-close trail. Config: lebprime_v3_4_0.profit_lock {enabled, trigger_r, keep_fraction, min_step_r}.
# floor_r: the lock never sits below entry + floor_r x risk once triggered. keep_fraction 0 + floor_r 0.1 = an instant
# break-even (+0.1R covers spread and commission) as soon as the price reaches +trigger_r, without a candle close.
# Default (23 Dec 2026 six-year test): instant break-even + 0.1R at +1R. The 13 Dec rule (keep 70% of the peak from
# +0.5R) is trigger_r 0.5, keep_fraction 0.7, floor_r 0; it tested worse (-0.139 vs -0.136 R/trade with a 1R broker stop).
PROFIT_LOCK_DEFAULTS = {"enabled": True, "trigger_r": 1.0, "keep_fraction": 0.0, "min_step_r": 0.05, "floor_r": 0.1}
PROFIT_LOCK_COMMENT = "LP340-LOCK"


# Engine events that end a trade (the bot closes whatever is still open at the broker).
TRADE_EXIT_EVENTS = {"TP2_HIT", "TP1_FINAL", "SL_HIT", "BE_EXIT", "TRAIL_EXIT", "EARLY_EXIT"}


class LiveLebPrimeEngine(LebPrimeEngine):
    """LebPrime engine with live logical-symbol ID prefixes only."""

    def _zone_id(self, demand: bool, bar: Candle) -> str:
        mapping = resolve_symbol(self.symbol)
        day = bar.timestamp[5:10].replace("-", "")
        side = "B" if demand else "S"
        timeframe = self.timeframe.replace("M", "") + "M" if self.timeframe.startswith("M") else self.timeframe
        return f"{mapping.id_prefix}-{timeframe}-{side}-{day}-LEB{self._sequence + 1:02d}"


@dataclass(slots=True)
class SimpleZone:
    """Minimal zone handle for broker actions on a zone the engine no longer holds."""

    engine_zone_id: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str:
    timestamp = pd.to_datetime(value, utc=True)
    return timestamp.isoformat()


@dataclass(slots=True)
class LiveContext:
    logical_symbol: str
    mt5_symbol: str
    timeframe: str
    engine: LebPrimeEngine
    last_closed_candle: str | None = None
    last_scan_time: str | None = None
    last_error: str | None = None
    heartbeat: str | None = None
    status: str = "IDLE"
    event_cursor: int = 0
    event_failures: int = 0
    candidate_cursor: int = 0
    bootstrapped: bool = False
    historical_active_trades: int = 0
    realtime_activations: int = 0
    last_execution_error: str | None = None
    # Candles MT5 sends and the engine refuses (see _refuse_frame / _reload_refused_context).
    refusals: int = 0                                   # scans in a row with the same refusal
    refusal_reason: str | None = None
    refused_candle: tuple[float, ...] | None = None     # MT5's prices for the disputed candle
    refused_since: datetime | None = None
    reload_attempts: int = 0
    reload_after: datetime | None = None                # no reload before this time
    last_reload: datetime | None = None
    reload_problem: str | None = None

    @property
    def key(self) -> str:
        return f"{self.logical_symbol}-{self.timeframe}"


MARKET_CLOSED_RETCODE = 10018   # MT5 TRADE_RETCODE_MARKET_CLOSED
AMBIGUOUS_SEND_REASON = "order_send_outcome_unknown"   # mt5_connector: the send may or may not have reached the broker
ORDER_WINDOW_REASONS = {"ROLLOVER_GUARD", "WEEKEND_GUARD", "OUTSIDE_TRADE_HOURS"}
WINDOW_CANCEL_PREFIX = "WINDOW_CANCELLED:"
# Exposure rules (``lebprime_v3_4_0.risk_cap``): an order skipped or cancelled for these reasons is re-tried by the
# window-restore loop, so it goes back to the broker once there is room again (the placement path re-checks everything).
EXPOSURE_REASONS = {"RISK_CAP", "PRICE_AREA_TAKEN", "EXPOSURE_UNAVAILABLE", "SIDE_LIMIT", "PENDING_RISK_CAP", "RISK_RESIZE"}
# Resting orders cancelled while a loss limit blocks new orders (``risk_limits.cancel_pending_when_blocked``);
# the restore loop puts them back once the limit clears.
RISK_GUARD_REASON = "RISK_GUARD"
# Waiting orders keep the lot they were sized with. When the balance falls, a resting order sized on the old balance
# risks more than risk_percent of the account if it fills. The resize check cancels such an order (MT5 cannot change
# the volume of a pending order) and the restore loop re-places it at once, sized on the current balance.
PENDING_RESIZE_DEFAULTS = {"enabled": True, "tolerance_pct": 10.0, "min_distance_r": 0.3, "allow_grow": False}
PENDING_RESIZE_CHECK_SECONDS = 15
# The loss limits could not be computed yet (no broker answer since the start); re-tried by the restore loop.
RISK_STATE_REASON = "LOSS_LIMITS_UNKNOWN"
DISK_FULL_REASON = "DISK_ALMOST_FULL"
RESTORABLE_REASONS = ORDER_WINDOW_REASONS | EXPOSURE_REASONS | {RISK_GUARD_REASON, RISK_STATE_REASON, DISK_FULL_REASON}
TRANSIENT_BLOCKS = {"spread_too_wide", "SPREAD_CHECK_FAILED", "margin_constraint", "fitted_volume_ratio_below_min", "MT5_NOT_CONNECTED", "TERMINAL_TRADING_NOT_ALLOWED", "ACCOUNT_TRADING_NOT_ALLOWED"}
RISK_CAP_CHECK_SECONDS = 15
EVENT_MAX_ATTEMPTS = 20   # scans one failing engine event is retried before it is skipped (~5 minutes)
WINDOW_RESTORE_PREFIX = "WINDOW_RESTORE_REQUESTED:"
WINDOW_RESTORE_RETRY_SECONDS = 60
# The last candle the engine holds has other prices in MT5 (30 Dec 2026: the bot started while MT5 still held an
# unfinished silver candle after a server crash; every later silver candle was refused for 3 h). After this many
# identical refusals in a row the history of that one context is read again.
MISALIGNED = "MISALIGNED_TIMESTAMPS"
CANDLES_REFUSED = "Candles refused"
REFUSALS_BEFORE_RELOAD = 3
RELOAD_WAIT_MINUTES = (1, 5, 15, 30, 60)   # wait after the 1st, 2nd, ... reload; the last value repeats
RELOAD_ATTEMPTS_RESET = timedelta(hours=2)  # accepted candles for this long after a reload: the next fault starts afresh
RELOAD_COMPARE_BARS = 200
RELOAD_MIN_COMPARED = 20
RELOAD_MIN_MATCH = 0.9     # a shifted clock or another price history disagrees on nearly every candle
CANDLE_ALERT_AFTER = timedelta(minutes=2)


class LebPrimeLiveService:
    """Own isolated engine contexts and bridge validated events to execution."""

    def __init__(
        self,
        config: dict[str, Any],
        db_path: str | Path,
        *,
        logger: Any | None = None,
        connector_factory: Callable[[SymbolMapping], Any] | None = None,
        risk_manager: Any | None = None,
        risk_state: dict[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.logger = logger
        self.connector_factory = connector_factory
        self.risk_manager = risk_manager
        self.risk_state = risk_state if risk_state is not None else {}
        self.repository = LebPrimeLiveRepository(db_path)
        self.connectors: dict[str, Any] = {}
        self.contexts: dict[str, LiveContext] = {}
        self.started = False
        self.startup_block_reason: str | None = None
        self.risk_guard: dict[str, Any] = {"blocked": False, "reasons": [], "computed": False}
        # Position ticket -> the engine stop the broker does not hold yet (see manage_stops).
        self._pending_stops: dict[str, dict[str, Any]] = {}
        self._last_stop_check = 0.0
        # Position ticket -> {"risk", "fill", "side", "peak_r"} for the profit lock (see manage_profit_lock).
        self._lock_state: dict[str, dict[str, Any]] = {}
        self._last_lock_check = 0.0
        # Logical symbol -> {"until", "quote"}: the broker refused with "market closed"; nothing is sent until then or
        # until a new quote arrives.
        self._market_closed: dict[str, dict[str, Any]] = {}
        # Position ticket -> a close the engine asked for and the broker has not confirmed (see _retry_pending_closes).
        self._pending_closes: dict[str, dict[str, Any]] = {}
        # Called after every context of a scan (main.py keeps the watchdog heartbeat fresh with it).
        self.progress_callback: Callable[[], None] | None = None
        self.last_scan_seconds: float | None = None
        self.last_scan_bars = 0
        self._build_contexts()

    def _strategy_config(self) -> dict[str, Any]:
        value = self.config.get(STRATEGY_NAME, {})
        return value if isinstance(value, dict) else {}

    def _parameters(self) -> dict[str, Any]:
        configured = self._strategy_config().get("parameters", {})
        parameters = dict(configured) if isinstance(configured, dict) else {}
        for name, value in {"gold_buffer": 1.0, "us30_buffer": 30.0, "nas_buffer": 15.0}.items():
            parameters.setdefault(name, value)  # defaults only: a configured buffer wins
        # Trade the zones TradingView shows for LebPrime Signals v3.4.0: zones live and die by the Pine
        # lifecycle (not by the bot's trades) and only the last 500 candles create zones, like a freshly
        # loaded chart ("Recent history bars" = 500). An explicit value in the config still wins.
        for name, value in V340_CHART_DEFAULTS.items():
            parameters.setdefault(name, value)
        for name, value in VSS3_LIVE_DEFAULTS.items():
            parameters.setdefault(name, value)
        return parameters

    def _parameters_for_timeframe(self, parameters: dict[str, Any], timeframe: str) -> dict[str, Any]:
        """``lebprime_v3_4_0.parameters_by_timeframe`` ({"M1": {"vss3_trend_filter": false}, ...}) overrides
        engine parameters for one timeframe; every other timeframe keeps ``parameters``."""
        result = copy.deepcopy(parameters)
        configured = self._strategy_config().get("parameters_by_timeframe", {})
        if isinstance(configured, dict):
            for key, overrides in configured.items():
                if isinstance(overrides, dict) and normalize_lebprime_timeframe(key) == timeframe:
                    result.update(copy.deepcopy(overrides))
        return result

    def _selected_symbols(self) -> list[str]:
        configured = self._strategy_config().get("symbols", list(DEFAULT_SYMBOLS))
        return [resolve_symbol(item).logical_symbol for item in configured]

    def _selected_timeframes(self) -> list[str]:
        configured = self._strategy_config().get("timeframes", list(TIMEFRAMES))
        return [normalize_lebprime_timeframe(item) for item in configured]

    def _timeframes_for(self, logical_symbol: str) -> list[str]:
        """``lebprime_v3_4_0.timeframes_by_symbol`` ({"NAS100": ["M3"], ...}) narrows the global list per symbol."""
        configured = self._strategy_config().get("timeframes_by_symbol", {})
        if isinstance(configured, dict):
            mapping = resolve_symbol(logical_symbol)
            for key in (logical_symbol, mapping.mt5_symbol):
                if isinstance(configured.get(key), list) and configured.get(key):
                    return [normalize_lebprime_timeframe(item) for item in configured[key]]
        return self._selected_timeframes()

    def _build_contexts(self) -> None:
        existing = self.contexts
        contexts: dict[str, LiveContext] = {}
        parameters = self._parameters()
        requested = self.__dict__.setdefault("_context_parameters", {})
        changed: list[str] = []
        for logical_symbol in self._selected_symbols():
            mapping = resolve_symbol(logical_symbol)
            for timeframe in self._timeframes_for(logical_symbol):
                key = f"{logical_symbol}-{timeframe}"
                wanted = self._parameters_for_timeframe(parameters, timeframe)
                if key in existing and requested.get(key) != wanted:
                    changed.append(key)
                elif key not in existing:
                    requested[key] = wanted
                contexts[key] = existing.get(key) or LiveContext(
                    logical_symbol=logical_symbol,
                    mt5_symbol=mapping.mt5_symbol,
                    timeframe=timeframe,
                    engine=LiveLebPrimeEngine(
                        self._parameters_for_timeframe(parameters, timeframe), symbol=logical_symbol, timeframe=timeframe
                    ),
                )
        self.contexts = contexts
        if changed:
            # A running engine keeps the parameters it was built with; the reload used to look applied and was not.
            self._log("lebprime_restart_required", {"reason": "ENGINE_PARAMETERS_CHANGED", "contexts": changed}, level="WARNING")
        removed = [key for key in existing if key not in contexts]
        if removed:
            symbols = {existing[key].logical_symbol for key in removed}
            live = [str(entry.get("mt5_order_ticket")) for symbol in symbols for entry in self.repository.broker_entries_for_symbol(symbol, ("PLACING", "PENDING", "FILLED"))
                    if str(entry.get("context_key")) in removed]
            if live:
                self._log("lebprime_removed_context_has_orders", {"contexts": removed, "order_tickets": live, "action": "these keep only their broker stop; close or cancel them, or add the market back"}, level="ERROR")

    def refresh_config(self, config: dict[str, Any]) -> None:
        was_enabled = self.enabled
        self.config = config
        for connector in self.connectors.values():
            # Only the XAUUSD connector (shared with main.py) got the new settings; the others kept the old ones.
            symbol = getattr(connector, "symbol", None)
            if symbol and isinstance(config.get("mt5"), dict) and hasattr(connector, "mt5_config"):
                own = {**config, "mt5": {**config["mt5"], "symbol": symbol}}
                connector.config, connector.mt5_config = own, own["mt5"]
        self._build_contexts()
        if was_enabled and not self.enabled:
            self.started = False
            self.startup_block_reason = None

    @property
    def enabled(self) -> bool:
        return bool(self._strategy_config().get("enabled", False))

    @property
    def live_requested(self) -> bool:
        return str(self._strategy_config().get("execution_mode", "DRY")).strip().upper() == "LIVE"

    @staticmethod
    def account_is_demo(account_info: Any, demo_trade_mode: int = 0) -> bool:
        if account_info is None:
            return False
        value = getattr(account_info, "trade_mode", None)
        return value is not None and int(value) == int(demo_trade_mode)

    def _connector(self, logical_symbol: str) -> Any:
        mapping = resolve_symbol(logical_symbol)
        if logical_symbol not in self.connectors:
            if self.connector_factory is None:
                raise RuntimeError("LebPrime connector factory is not configured")
            self.connectors[logical_symbol] = self.connector_factory(mapping)
        return self.connectors[logical_symbol]

    def start(self) -> tuple[bool, str]:
        if not self.enabled:
            self.started = False
            self._persist_runtime_state(False, "STRATEGY_DISABLED")
            return False, "STRATEGY_DISABLED"
        failures: list[str] = []
        for logical_symbol in self._selected_symbols():
            mapping = resolve_symbol(logical_symbol)
            try:
                connector = self._connector(logical_symbol)
                if not connector.ensure_initialized():
                    failures.append(f"{mapping.mt5_symbol}: MT5_NOT_CONNECTED")
                    continue
                if not connector.ensure_symbol_selected(mapping.mt5_symbol, log_details=True):
                    failures.append(f"{mapping.mt5_symbol}: SYMBOL_NOT_AVAILABLE")
                    continue
                if self.live_requested:
                    account = connector.get_account_info()
                    demo_mode = int(getattr(getattr(connector, "mt5", None), "ACCOUNT_TRADE_MODE_DEMO", 0))
                    if not self.account_is_demo(account, demo_mode):
                        failures.append(f"{mapping.mt5_symbol}: {ACCOUNT_NOT_CONFIRMED_DEMO}")
            except Exception as exc:
                failures.append(f"{mapping.mt5_symbol}: {exc}")
        if failures:
            self.started = False
            self.startup_block_reason = "; ".join(failures)
            self._persist_runtime_state(False, self.startup_block_reason)
            self._log("lebprime_v3_4_0_start_blocked", {"reason": self.startup_block_reason}, level="ERROR")
            return False, self.startup_block_reason
        self.started = True
        self.startup_block_reason = None
        self._persist_runtime_state(True, None)
        self._log("lebprime_v3_4_0_started", {"contexts": len(self.contexts), "execution_mode": "LIVE" if self.live_requested else "DRY"})
        return True, "STARTED"

    def _live_tick(self, connector: Any) -> Any | None:
        """The current tick without waiting, or None (market closed / no quote). Never raises."""
        try:
            if hasattr(connector, "get_latest_tick"):
                return connector.get_latest_tick()
            return connector.get_tick() if hasattr(connector, "get_tick") else None
        except Exception:
            return None

    def _report_progress(self) -> None:
        """Tell the runner the scan is alive (its heartbeat), so a long scan is not mistaken for a hang."""
        if self.progress_callback is not None:
            try:
                self.progress_callback()
            except Exception as exc:
                self._log("lebprime_progress_heartbeat_failed", {"error": str(exc)}, level="WARNING")

    def _log(self, event_type: str, payload: dict[str, Any], level: str = "INFO") -> None:
        if hasattr(self.logger, "structured"):
            self.logger.structured(event_type, payload, level=level)

    def _persist_runtime_state(self, started: bool, reason: str | None, now: datetime | None = None) -> None:
        timestamp = (now or _utc_now()).isoformat()
        self.repository.upsert_runtime_state(
            {
                "started": int(bool(started)),
                "pid": os.getpid() if started else None,
                "execution_mode": "LIVE" if self.live_requested else "DRY",
                "startup_block_reason": reason,
                "heartbeat": timestamp,
                "updated_at": timestamp,
            }
        )

    def _full_fetch_bars(self, context: LiveContext) -> int:
        bars = max(120, int(self._strategy_config().get("bars_to_fetch", 360)))
        window = int(context.engine.parameters.get("zone_window_bars", 0) or 0)
        if window > 0:
            # The zone window needs its own candles plus warm-up for ATR, average body and swings.
            bars = max(bars, window + WINDOW_WARMUP_BARS)
        return bars

    def _incremental_fetch_bars(self, context: LiveContext, now_utc: datetime, full: int) -> int | None:
        """Candles to request after the first fetch, or None when the full history is needed again."""
        if not context.bootstrapped or not context.last_closed_candle:
            return None
        minutes = self._timeframe_minutes(context.timeframe)
        elapsed = (pd.Timestamp(now_utc) - pd.Timestamp(context.last_closed_candle)).total_seconds() / 60.0
        if elapsed < 0:
            return None
        bars = int(math.ceil(elapsed / minutes)) + INCREMENTAL_OVERLAP_BARS
        return bars if bars < full else None

    @staticmethod
    def _frame_overlaps(frame: pd.DataFrame, last_closed: str) -> bool:
        if frame is None or frame.empty:
            return False
        column = "time" if "time" in frame.columns else "timestamp"
        return bool(pd.to_datetime(frame[column], utc=True).min() <= pd.Timestamp(last_closed))

    def _fetch_frame(self, context: LiveContext, now_utc: datetime) -> pd.DataFrame:
        connector = self._connector(context.logical_symbol)
        full = self._full_fetch_bars(context)
        incremental = self._incremental_fetch_bars(context, now_utc, full)
        if incremental is not None:
            # Only the newest candles: the engine already holds everything older.
            if context.timeframe == "M45":
                source = connector.fetch_rates("M15", incremental * 3 + 6, min_rows=1)
                if self._frame_overlaps(source, str(context.last_closed_candle)):
                    self.last_scan_bars += len(source)
                    return aggregate_m45(source, now_utc=now_utc).tail(incremental).reset_index(drop=True)
            else:
                frame = connector.fetch_rates(context.timeframe, incremental, min_rows=1)
                if self._frame_overlaps(frame, str(context.last_closed_candle)):
                    self.last_scan_bars += len(frame)
                    return frame
            self._log("lebprime_incremental_fetch_gap", {"context": context.key, "bars": incremental, "last_closed_candle": context.last_closed_candle}, level="WARNING")
        return self._fetch_full_frame(context, now_utc)

    def _fetch_full_frame(self, context: LiveContext, now_utc: datetime) -> pd.DataFrame:
        connector = self._connector(context.logical_symbol)
        full = self._full_fetch_bars(context)
        if context.timeframe == "M45":
            source = connector.fetch_rates("M15", full * 3 + 6, min_rows=3)
            self.last_scan_bars += len(source)
            return aggregate_m45(source, now_utc=now_utc).tail(full).reset_index(drop=True)
        frame = connector.fetch_rates(context.timeframe, full, min_rows=1)
        self.last_scan_bars += len(frame)
        return frame

    def scan_once(
        self,
        now_utc: datetime | None = None,
        *,
        execution_enabled: bool = True,
        execution_block_reason: str | None = None,
    ) -> dict[str, Any]:
        now = now_utc or _utc_now()
        if not self.enabled:
            return self.status_snapshot()
        if not self.started:
            started, _ = self.start()
            if not started:
                return self.status_snapshot()
        scan_started = time.monotonic()
        self.last_scan_bars = 0
        for context in self.contexts.values():
            try:
                frame = self._fetch_frame(context, now)
                # Healthy again as soon as candles arrive. The old ERROR used to stay until after process_frame, so
                # every zone found right after one failed fetch was dropped for good as CONTEXT_NOT_HEALTHY.
                context.status = "HEALTHY"
                self.process_frame(
                    context.key,
                    frame,
                    execute_new=execution_enabled,
                    execution_block_reason=execution_block_reason,
                )
                context.status = "HEALTHY"
                context.last_error = None
            except Exception as exc:
                context.status = "ERROR"
                context.last_error = str(exc)
                self._log("lebprime_context_error", {"context": context.key, "error": str(exc)}, level="ERROR")
            finally:
                context.last_scan_time = now.isoformat()
                context.heartbeat = now.isoformat()
                self._persist_context_safely(context, now)
            self._run_stop_manager_safely()
            self._report_progress()
        self._reload_refused_context(now)
        self._refresh_spread_status(now)
        if self.live_requested:
            stages = [self._reconcile_broker_execution, self._manage_orphaned_broker_entries, self._enforce_risk_cap,
                      self._resize_pending_to_balance, self._refresh_risk_guard, self._apply_order_window_guards]
            if execution_enabled and not execution_block_reason:
                stages.append(self._restore_window_cancelled_zones)
            for stage in stages:
                # One failed stage (a broker error while reconciling) must not skip the loss limit, the risk cap or
                # the weekend guard behind it.
                try:
                    stage(now)
                except Exception as exc:
                    self._log("lebprime_scan_stage_failed", {"stage": stage.__name__.strip("_"), "error": str(exc)}, level="ERROR")
        self._persist_runtime_state(True, None, now)
        self.last_scan_seconds = round(time.monotonic() - scan_started, 3)
        self._log("lebprime_scan_completed", {"seconds": self.last_scan_seconds, "contexts": len(self.contexts), "bars_fetched": self.last_scan_bars, "pending_stops": len(self._pending_stops)})
        return self.status_snapshot()

    def process_frame(
        self,
        context_key: str,
        frame: pd.DataFrame,
        *,
        execute_new: bool = True,
        execution_block_reason: str | None = None,
    ) -> None:
        context = self.contexts[context_key]
        if frame is None or frame.empty:
            return
        source = self._sorted_frame(frame)
        if not self._frame_is_aligned(context, source):
            return
        self._accept_frame(context)
        self._replay_candles(context, source, execute_new=execute_new, execution_block_reason=execution_block_reason)

    def _replay_candles(self, context: LiveContext, source: pd.DataFrame, *, execute_new: bool, execution_block_reason: str | None) -> None:
        if context.last_closed_candle:
            source = source[source["time"] > pd.Timestamp(context.last_closed_candle)]
        initial_bootstrap = not context.bootstrapped
        window = int(context.engine.parameters.get("zone_window_bars", 0) or 0)
        if initial_bootstrap and window > 0:
            # Like a freshly loaded TradingView chart: the older candles only warm up ATR / averages / swings,
            # zones are searched for in the last `window` candles.
            context.engine._scan_from_index = len(context.engine._bars) + max(0, len(source) - window)
        for _, row in source.iterrows():
            index = len(context.engine._bars)
            candle = Candle.from_row(index, {**row.to_dict(), "timestamp": row["time"].isoformat()})
            context.engine.process_bar(candle)
            context.last_closed_candle = candle.timestamp
            if not initial_bootstrap:
                self._consume_candidates(context)
                self._consume_events(context, execute=execute_new, execution_block_reason=execution_block_reason)
        if initial_bootstrap:
            self._consume_historical_events(context)
            context.historical_active_trades = int(context.engine.metrics().get("active_trades", 0) or 0)
            context.candidate_cursor = len(context.engine._candidate_diagnostics)
            context.event_cursor = len(context.engine.events())
        elif context.event_cursor < len(context.engine.events()):
            self._consume_events(context, execute=execute_new, execution_block_reason=execution_block_reason)   # retry
        context.bootstrapped = True

    @staticmethod
    def _sorted_frame(frame: pd.DataFrame) -> pd.DataFrame:
        source = frame.copy()
        time_column = "time" if "time" in source.columns else "timestamp"
        source["time"] = pd.to_datetime(source[time_column], utc=True)
        return source.sort_values("time").drop_duplicates("time", keep="last")

    def _frame_is_aligned(self, context: LiveContext, source: pd.DataFrame) -> bool:
        """Refuse a candle frame whose timestamps do not line up with what the engine already processed.

        A wrong broker-time offset relabels every candle by whole hours; the last hour then looks newer than the
        last processed candle and would be fed to the engine a second time (fake candles, zones and fills).
        Symptoms checked: a candle that has not closed yet by the clock, an engine clock ahead of real time, and a
        candle at the last processed time whose prices differ from the one the engine holds."""
        if source.empty:
            return True
        now = pd.Timestamp(_utc_now())
        duration = pd.Timedelta(minutes=self._timeframe_minutes(context.timeframe))
        newest = source["time"].iloc[-1]
        if newest + duration > now + pd.Timedelta(seconds=5):
            self._refuse_frame(context, "UNCLOSED_OR_FUTURE_CANDLE", {"last_candle": newest.isoformat()})
            return False
        if context.bootstrapped and context.last_closed_candle:
            last = pd.Timestamp(context.last_closed_candle)
            if last > now:
                self._refuse_frame(context, "ENGINE_CLOCK_AHEAD", {"last_closed_candle": last.isoformat()})
                return False
            same = source[source["time"] == last]
            bars = context.engine._bars
            if not same.empty and bars and pd.Timestamp(bars[-1].timestamp) == last:
                row, held = same.iloc[-1], bars[-1]
                if not self._same_prices(row, held):
                    self._refuse_frame(
                        context, MISALIGNED,
                        {"last_closed_candle": last.isoformat(), "held": self._prices(held), "mt5": self._prices(row)},
                        candle=self._prices(row),
                    )
                    return False
        return True

    @staticmethod
    def _prices(bar: Any) -> tuple[float, ...]:
        """open, high, low, close of a candle or a frame row."""
        value = bar.get if hasattr(bar, "get") else lambda key: getattr(bar, key)
        return tuple(float(value(key)) for key in ("open", "high", "low", "close"))

    def _same_prices(self, row: Any, held: Any) -> bool:
        return all(abs(a - b) <= 1e-9 for a, b in zip(self._prices(row), self._prices(held)))

    # ------------------------------------------------------------------ refused candles
    def _refuse_frame(self, context: LiveContext, reason: str, details: dict[str, Any], *, candle: tuple[float, ...] | None = None) -> None:
        if context.refusal_reason == reason and context.refused_candle == candle:
            context.refusals += 1
        else:   # another reason, or MT5 is still changing the disputed candle: count again
            context.refusals, context.refusal_reason, context.refused_candle = 1, reason, candle
        context.refused_since = context.refused_since or _utc_now()
        self._log("lebprime_frame_rejected", {"context": context.key, "reason": reason, "in_a_row": context.refusals, **details}, level="ERROR")

    def _accept_frame(self, context: LiveContext) -> None:
        if context.refused_since is not None:
            self._log("lebprime_candles_accepted_again", {"context": context.key, "refused_since": context.refused_since.isoformat(), "reloads": context.reload_attempts})
        context.refusals, context.refusal_reason, context.refused_candle, context.refused_since, context.reload_problem = 0, None, None, None, None
        if context.last_reload is not None and _utc_now() - context.last_reload >= RELOAD_ATTEMPTS_RESET:
            context.reload_attempts, context.reload_after, context.last_reload = 0, None, None

    def _candle_alert(self, context: LiveContext, now: datetime) -> str | None:
        """What the website shows while a context takes no candles (its zones and trails stand still)."""
        if context.refused_since is None or now - context.refused_since < CANDLE_ALERT_AFTER:
            return None
        text = f"{CANDLES_REFUSED} since {context.refused_since:%d %b %H:%M} UTC: {context.refusal_reason}"
        if context.reload_attempts:
            text += f"; {context.reload_attempts} reload(s) did not fix it"
        return f"{text} ({context.reload_problem})" if context.reload_problem else text

    def _reload_refused_context(self, now: datetime) -> None:
        """Read the history of ONE refused context again (at most one per scan, so the other markets keep their turn)."""
        due = [
            context for context in self.contexts.values()
            if context.refusal_reason == MISALIGNED and context.refusals >= REFUSALS_BEFORE_RELOAD
            and (context.reload_after is None or now >= context.reload_after)
        ]
        if not due:
            return
        context = min(due, key=lambda item: item.reload_attempts)   # one that keeps failing must not hold up the others
        context.reload_attempts += 1
        wait = RELOAD_WAIT_MINUTES[min(context.reload_attempts, len(RELOAD_WAIT_MINUTES)) - 1]
        context.reload_after, context.last_reload = now + timedelta(minutes=wait), now
        details = {"context": context.key, "attempt": context.reload_attempts, "last_closed_candle": context.last_closed_candle}
        held = context.engine._bars[-RELOAD_COMPARE_BARS - 1:]
        try:
            source = self._sorted_frame(self._fetch_full_frame(context, now))
            problem, compared = self._reload_problem(context, source)
            if problem is None:
                self._rebuild_engine(context, source)
        except Exception as exc:
            problem, compared = f"RELOAD_FAILED: {exc}", {}
        context.reload_problem = problem
        if problem is not None:
            self._log("lebprime_history_reload_refused", {**details, **compared, "reason": problem, "next_attempt_after": context.reload_after.isoformat()}, level="ERROR")
        else:
            fresh = {row["time"]: row for _, row in source.tail(len(held) * 2 + 10).iterrows()}
            changed = [bar.timestamp for bar in held if (row := fresh.get(pd.Timestamp(bar.timestamp))) is not None and not self._same_prices(row, bar)]
            self._log("lebprime_history_reloaded", {**details, **compared, "changed_candles": changed[-10:], "newest_candle": context.last_closed_candle,
                                                     "refused_since": context.refused_since and context.refused_since.isoformat()}, level="WARNING")
            self._accept_frame(context)
        self._persist_context_safely(context, now)
        self._report_progress()

    def _reload_problem(self, context: LiveContext, source: pd.DataFrame) -> tuple[str | None, dict[str, Any]]:
        """Why the fresh history must not replace the engine's, or None. A few corrected candles are fine; a history that
        disagrees broadly is a wrong clock or a data fault, which stays refused and visible."""
        connector = self._connector(context.logical_symbol)
        if getattr(connector, "market_data_degraded", False) is True:
            return "MT5_HISTORY_UNAVAILABLE", {}
        if source.empty:
            return "NO_CANDLES", {}
        last = pd.Timestamp(context.last_closed_candle)
        newest = source["time"].iloc[-1]
        if newest + pd.Timedelta(minutes=self._timeframe_minutes(context.timeframe)) > pd.Timestamp(_utc_now()) + pd.Timedelta(seconds=5):
            return "UNCLOSED_OR_FUTURE_CANDLE", {}
        if newest <= last:
            return "NO_NEWER_CANDLE", {}   # MT5 may still be finishing the disputed candle
        bars = context.engine._bars
        if len(source) < 0.9 * min(len(bars), self._full_fetch_bars(context)):
            return "MT5_HISTORY_TOO_SHORT", {"candles": len(source), "held": len(bars)}
        fresh = {row["time"]: row for _, row in source[source["time"] >= pd.Timestamp(bars[-min(len(bars), RELOAD_COMPARE_BARS + 1)].timestamp)].iterrows()}
        if last not in fresh or self._prices(fresh[last]) != context.refused_candle:
            return "CANDLE_STILL_CHANGING", {}
        earlier = [bar for bar in bars[-RELOAD_COMPARE_BARS - 1:-1] if pd.Timestamp(bar.timestamp) >= source["time"].iloc[0]]
        matching = sum(1 for bar in earlier if (row := fresh.get(pd.Timestamp(bar.timestamp))) is not None and self._same_prices(row, bar))
        compared = {"compared": len(earlier), "matching": matching}
        if len(earlier) < RELOAD_MIN_COMPARED:
            return "TOO_FEW_CANDLES_TO_COMPARE", compared
        if matching < RELOAD_MIN_MATCH * len(earlier):
            return "HISTORY_DIFFERS", compared
        return None, compared

    def _rebuild_engine(self, context: LiveContext, source: pd.DataFrame) -> None:
        """Build the engine again from ``source``, exactly as a restart of the bot does for this context: every zone in it
        is history (never sent as a new order), and the broker keeps its orders, positions and stops. On any error the
        old engine stays."""
        names = ("engine", "last_closed_candle", "bootstrapped", "event_cursor", "event_failures", "candidate_cursor", "historical_active_trades")
        before = {name: getattr(context, name) for name in names}
        parameters = self.__dict__.get("_context_parameters", {}).get(context.key) or context.engine.parameters
        try:
            context.engine = LiveLebPrimeEngine(copy.deepcopy(parameters), symbol=context.logical_symbol, timeframe=context.timeframe)
            context.last_closed_candle, context.bootstrapped = None, False
            context.event_cursor = context.event_failures = context.candidate_cursor = 0
            self._replay_candles(context, source, execute_new=False, execution_block_reason="HISTORICAL_REPLAY")
        except Exception:
            for name, value in before.items():
                setattr(context, name, value)
            raise

    def process_closed_candle(self, context_key: str, candle: Candle, *, execute: bool = True) -> None:
        """Process one known-closed candle; useful for runtime adapters and tests."""
        context = self.contexts[context_key]
        context.bootstrapped = True
        normalized = Candle(
            index=len(context.engine._bars),
            timestamp=_iso(candle.timestamp),
            open=float(candle.open),
            high=float(candle.high),
            low=float(candle.low),
            close=float(candle.close),
            tick_volume=float(candle.tick_volume),
            spread=float(candle.spread),
            real_volume=float(candle.real_volume),
        )
        context.engine.process_bar(normalized)
        context.last_closed_candle = normalized.timestamp
        self._consume_candidates(context)
        self._consume_events(context, execute=execute, execution_block_reason=None if execute else "EXECUTION_DISABLED")

    def _consume_candidates(self, context: LiveContext) -> None:
        diagnostics = context.engine._candidate_diagnostics
        for candidate in diagnostics[context.candidate_cursor :]:
            self._record_event(
                context,
                str(candidate.get("candidate_id") or candidate.get("zone_id") or "UNKNOWN"),
                "CANDIDATE",
                str(candidate.get("candidate_time") or context.last_closed_candle or _utc_now().isoformat()),
                metadata={key: value for key, value in candidate.items() if key != "pending_bars_json"},
            )
        context.candidate_cursor = len(diagnostics)

    def _consume_historical_events(self, context: LiveContext) -> None:
        zones = {zone.engine_zone_id: zone for zone in context.engine.zones()}
        for event in context.engine.events():
            zone = zones.get(event.zone_engine_id)
            if zone is None:
                continue
            if event.event_type == "LIMIT_CREATED":
                self._register_limit(
                    context, zone, event, execute=False, historical=True,
                    execution_block_reason="HISTORICAL_REPLAY",
                )
            else:
                self._track_lifecycle(context, zone, event, execute=False, historical=True, execution_block_reason="HISTORICAL_REPLAY")

    def _consume_events(self, context: LiveContext, *, execute: bool, execution_block_reason: str | None) -> None:
        events = context.engine.events()
        zones = {zone.engine_zone_id: zone for zone in context.engine.zones()}
        while context.event_cursor < len(events):
            event = events[context.event_cursor]
            try:
                self._consume_event(context, zones.get(event.zone_engine_id), event, execute=execute, execution_block_reason=execution_block_reason)
            except Exception as exc:
                # Retried on the next scan (~15 s). The cursor used to stay behind the whole batch until the next
                # candle, up to 4 h on H4, and a stop move or an exit waited with it.
                context.event_failures += 1
                self._log("lebprime_event_failed", {"context": context.key, "zone_id": event.zone_engine_id, "event": event.event_type,
                                                     "attempt": context.event_failures, "error": str(exc)}, level="ERROR")
                if context.event_failures < EVENT_MAX_ATTEMPTS:
                    raise
            context.event_failures = 0
            context.event_cursor += 1

    def _consume_event(self, context: LiveContext, zone: ZoneRecord | None, event: ZoneEvent, *, execute: bool, execution_block_reason: str | None) -> None:
        if zone is not None:
            if event.event_type == "LIMIT_CREATED":
                self._register_limit(
                    context, zone, event, execute=execute, historical=False,
                    execution_block_reason=execution_block_reason,
                )
            else:
                self._track_lifecycle(
                    context,
                    zone,
                    event,
                    execute=execute,
                    historical=False,
                    execution_block_reason=execution_block_reason,
                )

    @staticmethod
    def _family_id(zone: ZoneRecord) -> str:
        digest = hashlib.sha1(zone.engine_zone_id.encode("utf-8")).hexdigest()[:12].upper()
        side = "B" if zone.side == "DEMAND" else "S"
        return f"LPF-{zone.symbol}-{side}-{digest}"

    def _zone_payload(self, context: LiveContext, zone: ZoneRecord, now: str) -> dict[str, Any]:
        existing = self.repository.zone(zone.engine_zone_id) or {}
        return {
            "zone_id": zone.engine_zone_id,
            "logical_symbol": context.logical_symbol,
            "mt5_symbol": context.mt5_symbol,
            "timeframe": context.timeframe,
            "side": "BUY" if zone.side == "DEMAND" else "SELL",
            "zone_bottom": zone.zone_bottom,
            "zone_top": zone.zone_top,
            "entry1": zone.entry1,
            "entry2": zone.entry2,
            "stop_loss": zone.sl_price,
            "tp1": zone.tp1_price,
            "tp2": zone.tp2_price,
            "buffer_used": zone.buffer_used,
            "family_id": existing.get("family_id"),
            "execution_primary": int(existing.get("execution_primary", 0)),
            "execution_status": existing.get("execution_status", "THEORETICAL"),
            "suppressed_by_zone_id": existing.get("suppressed_by_zone_id"),
            "duplicate_reason": existing.get("duplicate_reason"),
            "entry1_order_id": existing.get("entry1_order_id"),
            "entry2_order_id": existing.get("entry2_order_id"),
            "theoretical_state": zone.terminal_state or ("ACTIVE" if zone.activated_bar_index is not None else "PENDING"),
            "created_at": existing.get("created_at", zone.limit_created_time or now),
            "updated_at": now,
            "metadata": {
                "indicator_version": zone.indicator_version,
                "engine_version": zone.engine_version,
                # Phase 3 recording: market values at candidate / limit / fills / TP1 / exit, plus outcome.
                **{key: value for key, value in (zone.metadata or {}).items() if key in RECORDED_ZONE_KEYS},
                "result_r": zone.result_r,
                "exit_price": zone.exit_price,
                "mfe_r": zone.mfe_r,
                "mae_r": zone.mae_r,
            },
        }

    def _register_limit(
        self,
        context: LiveContext,
        zone: ZoneRecord,
        event: ZoneEvent,
        *,
        execute: bool,
        historical: bool = False,
        execution_block_reason: str | None = None,
    ) -> None:
        now = event.timestamp
        payload = self._zone_payload(context, zone, now)
        existing_zone = self.repository.zone(zone.engine_zone_id)
        if existing_zone is not None:
            if historical and not self.repository.broker_entries_for_zone(zone.engine_zone_id):
                if existing_zone.get("execution_status") == "PRIMARY_PENDING":
                    existing_zone["execution_status"] = "HISTORICAL_REPLAY"
                    existing_zone["updated_at"] = now
                    existing_zone["metadata"] = {"migrated_historical_replay": True}
                    self.repository.upsert_zone(existing_zone)
                self._persist_ineligible_entries(context, zone, existing_zone, "HISTORICAL_REPLAY", historical=True)
                return
            if (not historical and execute and self.live_requested and self.started and existing_zone.get("execution_status") == "PRIMARY_PENDING"
                    and not self.repository.broker_entries_for_zone(zone.engine_zone_id)):
                self._execute_primary(context, zone, existing_zone)   # the first attempt died on a broker error before any order
                return
            self._log_pending_skips_for_existing(context, zone, existing_zone)
            return
        side = payload["side"]
        family_id = self._family_id(zone)
        family_payload = {
            "family_id": family_id,
            "logical_symbol": context.logical_symbol,
            "side": side,
            "zone_bottom": zone.zone_bottom,
            "zone_top": zone.zone_top,
            "primary_zone_id": zone.engine_zone_id,
            "status": "PENDING",
            "created_at": now,
            "updated_at": now,
        }
        self.repository.upsert_family(family_payload)
        initial_status = "HISTORICAL_REPLAY" if historical else "PRIMARY_PENDING"
        payload.update({"family_id": family_id, "execution_primary": 1, "execution_status": initial_status})
        self.repository.upsert_zone(payload)
        self._record_event(
            context, zone.engine_zone_id, "LIMIT_CREATED", now, price=event.price, family_id=family_id,
            metadata={"historical": bool(historical), "execution_eligible": bool(not historical and execute and self.live_requested)},
        )
        if historical:
            self._persist_ineligible_entries(context, zone, payload, "HISTORICAL_REPLAY", historical=True)
            return
        if not self.live_requested:
            payload["execution_status"] = "DRY_RUN_PRIMARY"
            self.repository.upsert_zone(payload)
            self._persist_ineligible_entries(context, zone, payload, "DRY_MODE")
            return
        if not execute:
            reason = execution_block_reason or "EXECUTION_DISABLED"
            payload["execution_status"] = "EXECUTION_SKIPPED"
            self.repository.upsert_zone(payload)
            context.last_execution_error = reason
            self._persist_ineligible_entries(context, zone, payload, reason)
            return
        if not self.started:
            payload["execution_status"] = "EXECUTION_SKIPPED"
            self.repository.upsert_zone(payload)
            context.last_execution_error = "RUNTIME_NOT_STARTED"
            self._persist_ineligible_entries(context, zone, payload, "RUNTIME_NOT_STARTED")
            return
        if context.status not in {"HEALTHY", "IDLE"}:
            payload["execution_status"] = "EXECUTION_SKIPPED"
            self.repository.upsert_zone(payload)
            context.last_execution_error = "CONTEXT_NOT_HEALTHY"
            self._persist_ineligible_entries(context, zone, payload, "CONTEXT_NOT_HEALTHY")
            return
        self._execute_primary(context, zone, payload)

    def _preflight(self, context: LiveContext, connector: Any) -> tuple[bool, str, Any | None]:
        if not self._disk_ok():
            return False, DISK_FULL_REASON, None
        if not connector.is_connected() and not connector.ensure_connection():
            return False, "MT5_NOT_CONNECTED", None
        account = connector.get_account_info()
        demo_mode = int(getattr(getattr(connector, "mt5", None), "ACCOUNT_TRADE_MODE_DEMO", 0))
        if not self.account_is_demo(account, demo_mode):
            return False, ACCOUNT_NOT_CONFIRMED_DEMO, account
        if not bool(getattr(account, "trade_allowed", False)):
            return False, "ACCOUNT_TRADING_NOT_ALLOWED", account
        terminal = connector.get_terminal_info()
        if terminal is not None and not bool(getattr(terminal, "trade_allowed", True)):
            return False, "TERMINAL_TRADING_NOT_ALLOWED", account
        if not connector.ensure_symbol_selected(context.mt5_symbol):
            return False, "SYMBOL_NOT_TRADABLE", account
        spread_limit = self._spread_limit(context.logical_symbol, context.mt5_symbol)
        spread = connector.spread_check_stage(spread_limit)
        self._persist_spread_status(context, connector, spread, spread_limit)
        if not bool(spread.get("ok")):
            return False, str(spread.get("reason_code") or "SPREAD_CHECK_FAILED"), account
        max_symbol_exposure = int(self.config.get("risk", {}).get("max_trades_per_symbol", 0) or 0)
        if max_symbol_exposure > 0:
            positions = connector.get_bot_positions()
            pending_orders = connector.get_pending_orders()
            if len(positions) + len(pending_orders) >= max_symbol_exposure:
                return False, "SYMBOL_EXPOSURE_LIMIT", account
        return True, "OK", account

    def _disk_ok(self) -> bool:
        """False when under ``lebprime_v3_4_0.min_free_disk_mb`` (default 200) is left where the bot's database lives:
        an order the bot cannot write down is an order it cannot manage after a restart (25 Dec 2026, disk full)."""
        minimum = float(self._strategy_config().get("min_free_disk_mb", 200) or 0)
        try:
            return minimum <= 0 or shutil.disk_usage(self.repository.db_path.parent).free >= minimum * 1024 * 1024
        except OSError:
            return True

    def _spread_limit(self, logical_symbol: str, broker_symbol: str | None = None) -> float:
        strategy = self._strategy_config()
        configured = strategy.get("max_spread_points_by_symbol", {})
        if isinstance(configured, dict):
            for key in (logical_symbol, broker_symbol):
                if key and configured.get(key) not in (None, ""):
                    return float(configured[key])
        return float(strategy.get("max_spread_points", self.config.get("execution", {}).get("max_spread_points", 25.0)))

    def _persist_spread_status(self, context: LiveContext, connector: Any, stage: dict[str, Any], limit: float) -> None:
        payload = stage.get("payload", {}) if isinstance(stage, dict) else {}
        tick = payload.get("tick", {}) if isinstance(payload.get("tick", {}), dict) else {}
        try:
            spec = connector.get_symbol_spec()
        except Exception:
            spec = {}
        bid = tick.get("bid")
        ask = tick.get("ask")
        point = float(spec.get("point", 0.0) or 0.0)
        spread_price = (float(ask) - float(bid)) if ask is not None and bid is not None else None
        self.repository.upsert_spread_status(
            {
                "logical_symbol": context.logical_symbol,
                "broker_symbol": context.mt5_symbol,
                "bid": bid,
                "ask": ask,
                "point": point,
                "digits": spec.get("digits"),
                "spread_price": spread_price,
                "spread_points": payload.get("spread_points"),
                "max_spread_points": float(limit),
                "status": "PASS" if stage.get("ok") else "BLOCKED_PRECHECK",
                "rejection_reason": None if stage.get("ok") else str(stage.get("reason_code") or "SPREAD_CHECK_FAILED"),
                "updated_at": _utc_now().isoformat(),
            }
        )

    def _refresh_spread_status(self, now: datetime) -> None:
        for logical_symbol in self._selected_symbols():
            context = next((item for item in self.contexts.values() if item.logical_symbol == logical_symbol), None)
            if context is None:
                continue
            try:
                connector = self._connector(logical_symbol)
                limit = self._spread_limit(logical_symbol, context.mt5_symbol)
                stage = connector.spread_check_stage(limit)
                self._persist_spread_status(context, connector, stage, limit)
            except Exception as exc:
                self.repository.upsert_spread_status(
                    {
                        "logical_symbol": logical_symbol, "broker_symbol": context.mt5_symbol,
                        "status": "UNAVAILABLE", "rejection_reason": str(exc),
                        "max_spread_points": self._spread_limit(logical_symbol, context.mt5_symbol),
                        "updated_at": now.isoformat(),
                    }
                )

    @staticmethod
    def _broker_stop(context: LiveContext, zone: ZoneRecord) -> float:
        """Stop sent to MT5: the emergency stop under the candle-close SL rule, else the structural SL.

        With the candle-close rule the real SL is enforced by the bot at candle close (engine SL_HIT ->
        close at market); the broker only holds a wider emergency stop for gaps or the bot being offline.
        """
        hard_stop = context.engine.hard_stop_price(zone)
        return float(hard_stop) if hard_stop is not None else float(zone.sl_price)

    def _entry_specs(self, zone: ZoneRecord) -> list[tuple[int, str, float]]:
        values = [(1, "ENTRY1", zone.entry1), (2, "ENTRY2", zone.entry2)]
        context = next((item for item in self.contexts.values() if item.logical_symbol == zone.symbol and item.timeframe == zone.timeframe), None)
        if context is not None and context.engine._single_entry():
            values = values[:1]  # Entry 2 off (Trail exit or entry2_mode Off): only Entry 1 goes to the broker
        return [(number, label, float(value)) for number, label, value in values if value is not None]

    @staticmethod
    def _broker_target(context: LiveContext, zone: ZoneRecord) -> float:
        """TP sent to MT5: none (0) for the Trail exit, else TP2."""
        return 0.0 if context.engine._trail_exit() else float(zone.tp2_price)

    @staticmethod
    def _idempotency_key(context_key: str, zone_id: str, entry_number: int) -> str:
        return f"{STRATEGY_NAME}:{context_key}:{zone_id}:{int(entry_number)}"

    def _broker_entry_payload(
        self,
        context: LiveContext,
        zone: ZoneRecord,
        entry_number: int,
        entry: float,
        *,
        status: str,
        historical: bool = False,
        eligible: bool = False,
        failure_reason: str | None = None,
        **updates: Any,
    ) -> dict[str, Any]:
        existing = self.repository.broker_entry(zone.engine_zone_id, entry_number) or {}
        label = f"ENTRY{entry_number}"
        now = _utc_now().isoformat()
        payload = {
            "idempotency_key": self._idempotency_key(context.key, zone.engine_zone_id, entry_number),
            "zone_id": zone.engine_zone_id,
            "context_key": context.key,
            "entry_number": entry_number,
            "logical_symbol": context.logical_symbol,
            "broker_symbol": context.mt5_symbol,
            "side": "BUY" if zone.side == "DEMAND" else "SELL",
            "order_type": "BUY_LIMIT" if zone.side == "DEMAND" else "SELL_LIMIT",
            "entry_price": entry,
            "normalized_price": existing.get("normalized_price"),
            "volume": existing.get("volume"),
            "sl": existing.get("sl", self._broker_stop(context, zone)),
            "tp": existing.get("tp", self._broker_target(context, zone)),
            "mt5_order_ticket": existing.get("mt5_order_ticket"),
            "mt5_deal_ticket": existing.get("mt5_deal_ticket"),
            "mt5_position_ticket": existing.get("mt5_position_ticket"),
            "broker_status": status,
            "broker_created_at": existing.get("broker_created_at"),
            "broker_filled_at": existing.get("broker_filled_at"),
            "broker_closed_at": existing.get("broker_closed_at"),
            "failure_reason": failure_reason,
            "historical": int(bool(historical)),
            "execution_eligible": int(bool(eligible)),
            "comment": self._order_comment(zone.engine_zone_id, label),
            "updated_at": now,
        }
        payload.update(updates)
        return payload

    def _persist_ineligible_entries(
        self,
        context: LiveContext,
        zone: ZoneRecord,
        zone_payload: dict[str, Any],
        reason: str,
        *,
        historical: bool = False,
    ) -> None:
        status = "HISTORICAL_REPLAY" if historical else "NOT_PLACED"
        for entry_number, _, entry in self._entry_specs(zone):
            self.repository.upsert_broker_entry(
                self._broker_entry_payload(
                    context, zone, entry_number, entry, status=status, historical=historical,
                    eligible=False, failure_reason=reason,
                )
            )
            self._log(
                "lebprime_pending_order_skipped",
                {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "reason": reason},
                level="INFO" if historical or reason == "DRY_MODE" else "WARNING",
            )

    def _log_pending_skips_for_existing(self, context: LiveContext, zone: ZoneRecord, row: dict[str, Any]) -> None:
        for entry_number, _, _ in self._entry_specs(zone):
            existing = self.repository.broker_entry(zone.engine_zone_id, entry_number)
            key = self._idempotency_key(context.key, zone.engine_zone_id, entry_number)
            self._log(
                "lebprime_duplicate_check",
                {
                    "context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number,
                    "idempotency_key": key, "matched_existing_key": (existing or {}).get("idempotency_key"),
                    "matched_ticket": (existing or {}).get("mt5_order_ticket"), "decision": "SUPPRESS",
                    "reason": "EXACT_ZONE_EVENT_ALREADY_PERSISTED",
                },
            )
            self._log(
                "lebprime_pending_order_skipped",
                {
                    "context": context.key,
                    "zone_id": zone.engine_zone_id,
                    "entry_number": entry_number,
                    "reason": "IDEMPOTENCY_DUPLICATE",
                    "broker_status": (existing or {}).get("broker_status") or row.get("execution_status"),
                },
            )

    @staticmethod
    def _item_value(item: Any, name: str, default: Any = None) -> Any:
        return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)

    def _find_existing_broker_evidence(self, connector: Any, comment: str, *, ignore_history_tickets: set[str] | None = None) -> dict[str, Any] | None:
        cancelled_states = {getattr(getattr(connector, "mt5", None), name, default) for name, default in
                            (("ORDER_STATE_CANCELED", -9991), ("ORDER_STATE_EXPIRED", -9992), ("ORDER_STATE_REJECTED", -9993))}
        sources = (
            ("PENDING", "get_pending_orders"),
            ("ORDER_HISTORY", "get_bot_order_history"),
            ("FILLED", "get_bot_deal_history"),
        )
        for status, method_name in sources:
            if not hasattr(connector, method_name):
                continue
            for item in getattr(connector, method_name)() or []:
                if str(self._item_value(item, "comment", "") or "") != comment:
                    continue
                ticket = self._item_value(item, "order") or self._item_value(item, "ticket")
                if status == "ORDER_HISTORY" and ignore_history_tickets and str(ticket or "") in ignore_history_tickets:
                    continue  # the order this window restoration replaces (a fill would still show as a deal)
                if status == "ORDER_HISTORY" and ignore_history_tickets is not None and self._item_value(item, "state") in cancelled_states:
                    continue  # an earlier cancelled order of the same zone: without this a zone could be restored only once
                evidence = {"broker_status": status, "mt5_order_ticket": str(ticket or "")}
                if status == "FILLED":
                    evidence.update(
                        {
                            "mt5_deal_ticket": str(self._item_value(item, "ticket", "") or ""),
                            "mt5_position_ticket": str(self._item_value(item, "position_id", "") or ""),
                            "fill_price": self._item_value(item, "price"),
                            "volume": self._item_value(item, "volume"),
                        }
                    )
                return evidence
        return None

    def _pending_price_reason(self, connector: Any, direction: str, entry: float) -> str | None:
        if not hasattr(connector, "get_tick"):
            return "BROKER_TICK_UNAVAILABLE"
        tick = connector.get_tick()
        if tick is None:
            return "BROKER_TICK_UNAVAILABLE"
        if direction == "LONG" and entry >= float(self._item_value(tick, "ask", 0.0) or 0.0):
            return "ENTRY_ALREADY_CROSSED"
        if direction == "SHORT" and entry <= float(self._item_value(tick, "bid", 0.0) or 0.0):
            return "ENTRY_ALREADY_CROSSED"
        return None

    def _execute_primary(self, context: LiveContext, zone: ZoneRecord, payload: dict[str, Any]) -> None:
        connector = self._connector(context.logical_symbol)
        candidates: list[tuple[int, str, float]] = []
        successful_statuses = {"PLACING", "PENDING", "ORDER_HISTORY", "FILLED", "CLOSED", "CANCELLED"}
        for entry_number, label, entry in self._entry_specs(zone):
            key = self._idempotency_key(context.key, zone.engine_zone_id, entry_number)
            existing = self.repository.broker_entry(zone.engine_zone_id, entry_number)
            if existing and (
                existing.get("broker_status") in successful_statuses
                or existing.get("mt5_order_ticket")
                or existing.get("mt5_deal_ticket")
                or existing.get("historical")
            ):
                self._log(
                    "lebprime_duplicate_check",
                    {
                        "context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number,
                        "idempotency_key": key, "matched_existing_key": existing.get("idempotency_key"),
                        "matched_ticket": existing.get("mt5_order_ticket"), "decision": "SUPPRESS",
                        "reason": "EXACT_IDEMPOTENCY_KEY_ALREADY_PROCESSED",
                    },
                )
                continue
            comment = self._order_comment(zone.engine_zone_id, label)
            restore_reason = str((existing or {}).get("failure_reason") or "")
            replaced = {restore_reason.split(":", 1)[1]} if restore_reason.startswith(WINDOW_RESTORE_PREFIX) and ":" in restore_reason else None
            evidence = self._find_existing_broker_evidence(connector, comment, ignore_history_tickets=replaced)
            if evidence is not None:
                recovered = self._broker_entry_payload(context, zone, entry_number, entry, status=evidence["broker_status"], eligible=True, **{key: value for key, value in evidence.items() if key != "broker_status"})
                self.repository.upsert_broker_entry(recovered)
                payload[f"{label.lower()}_order_id"] = recovered.get("mt5_order_ticket")
                self._log(
                    "lebprime_duplicate_check",
                    {
                        "context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number,
                        "idempotency_key": key, "matched_existing_key": recovered["idempotency_key"],
                        "matched_ticket": recovered.get("mt5_order_ticket"), "decision": "SUPPRESS",
                        "reason": "EXACT_BROKER_COMMENT_RECOVERED",
                    },
                )
                continue
            self._log(
                "lebprime_duplicate_check",
                {
                    "context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number,
                    "idempotency_key": key, "matched_existing_key": None, "matched_ticket": None,
                    "decision": "PASS", "reason": "NO_EXACT_ENTRY_MATCH",
                },
            )
            candidates.append((entry_number, label, entry))
        if not candidates:
            return
        guard = self._new_order_block_reason(context, zone, _utc_now())
        if guard:
            self._execution_rejected(context, zone, payload, "RISK_BLOCKED" if guard.startswith("RISK_") else "BLOCKED_PRECHECK", guard, [], connector)
            return
        ok, reason, account = self._preflight(context, connector)
        if not ok:
            event_type = "RISK_BLOCKED" if reason == "SYMBOL_EXPOSURE_LIMIT" else "BLOCKED_PRECHECK"
            self._execution_rejected(context, zone, payload, event_type, reason, [], connector)
            return
        reduced_risk = False
        if self.risk_manager is None:
            reason = "RISK_MANAGER_UNAVAILABLE"
            risk_gate = {"live_allowed": False, "reasons": [reason]}
        else:
            risk_gate = self.risk_manager.evaluate_risk_gate(
                self.risk_state,
                account,
                _utc_now(),
                "LEBPRIME_24H",
                live_requested=True,
            )
            reduced_risk = bool(risk_gate.get("reduced_risk"))
        if not bool(risk_gate.get("live_allowed")):
            reasons = risk_gate.get("reasons", [])
            self._execution_rejected(context, zone, payload, "RISK_BLOCKED", ",".join(str(item) for item in reasons) or "RISK_BLOCKED", [], connector)
            return

        symbol_spec = connector.get_symbol_spec(force_refresh=True)
        direction = "LONG" if zone.side == "DEMAND" else "SHORT"
        sent: list[tuple[int, str]] = []
        broker_stop = self._broker_stop(context, zone)
        for entry_number, label, entry in candidates:
            min_sl = self._min_sl_price(context, symbol_spec)
            if min_sl > 0 and abs(entry - float(broker_stop)) + 1e-12 < min_sl:
                self._execution_rejected(context, zone, payload, "BLOCKED_PRECHECK", f"SL_BELOW_MIN:{abs(entry - float(broker_stop)):.5f}<{min_sl:.5f}", sent, connector)
                return
            sizing, trade_plan, risk_price = self._size_entry(context, zone, entry_number, entry, symbol_spec, account, reduced_risk)
            if not sizing.get("valid"):
                # Say exactly why: the risk budget, the lot it buys and the broker/config minimum.
                self._log(
                    "lebprime_sizing_blocked",
                    {
                        "context": context.key,
                        "zone_id": zone.engine_zone_id,
                        "entry_number": entry_number,
                        "reason": sizing.get("reason_code") or sizing.get("reason"),
                        "balance": float(getattr(account, "balance", 0.0) or 0.0),
                        "sl_distance_price": risk_price,
                        "raw_lot": sizing.get("raw_lot"),
                        "min_volume": sizing.get("min_volume"),
                        "broker_volume_min": symbol_spec.get("volume_min"),
                        "config_min_lot": self.config.get("risk", {}).get("min_lot"),
                    },
                    level="WARNING",
                )
                self._execution_rejected(context, zone, payload, "RISK_BLOCKED", str(sizing.get("reason_code") or sizing.get("reason")), sent, connector)
                return
            volume = float(sizing["volume"])
            order_type = connector.pending_order_type(direction)
            required_margin = float(connector.calculate_margin(order_type, volume, entry))
            margin = self.risk_manager.fit_volume_to_margin(
                volume,
                account,
                symbol_spec,
                lambda candidate_volume: connector.calculate_margin(order_type, candidate_volume, entry),
            )
            if not margin.get("valid"):
                self._log(
                    "lebprime_margin_blocked",
                    {
                        "context": context.key,
                        "zone_id": zone.engine_zone_id,
                        "entry_number": entry_number,
                        "reason": margin.get("reason_code") or margin.get("reason"),
                        "volume": volume,
                        "required_margin": required_margin,
                        "free_margin": float(getattr(account, "margin_free", 0.0) or 0.0),
                        "equity": float(getattr(account, "equity", 0.0) or 0.0),
                        "broker_volume_min": symbol_spec.get("volume_min"),
                    },
                    level="WARNING",
                )
                self._execution_rejected(context, zone, payload, "RISK_BLOCKED", str(margin.get("reason_code") or margin.get("reason")), sent, connector)
                return
            exposure_block = self._exposure_block_reason(context, zone, entry_number, direction, entry, float(broker_stop), float(margin["volume"]), symbol_spec, account)
            if exposure_block:
                self._execution_rejected(context, zone, payload, "BLOCKED_PRECHECK", exposure_block, sent, connector)
                return
            request, request_reason, _ = connector.build_pending_limit_request(
                direction=direction,
                volume=float(margin["volume"]),
                entry_price=entry,
                sl=broker_stop,
                tp=self._broker_target(context, zone),
                comment=self._order_comment(zone.engine_zone_id, label),
            )
            if request is None:
                self._execution_rejected(context, zone, payload, "BLOCKED_PRECHECK", request_reason, sent, connector)
                return
            normalized_entry = float(request["price"])
            normalized_sl = float(request["sl"])
            normalized_tp = float(request["tp"])
            volume = float(request["volume"])
            crossed_reason = self._pending_price_reason(connector, direction, normalized_entry)
            if crossed_reason:
                rejected = self._broker_entry_payload(
                    context, zone, entry_number, entry, status="NOT_PLACED", eligible=False,
                    failure_reason=crossed_reason, normalized_price=normalized_entry, volume=volume,
                    sl=normalized_sl, tp=normalized_tp,
                )
                self.repository.upsert_broker_entry(rejected)
                payload["execution_status"] = "BROKER_PENDING_NOT_PLACED"
                self.repository.upsert_zone(payload)
                context.last_execution_error = crossed_reason
                self._log("lebprime_pending_order_skipped", {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "reason": crossed_reason}, level="WARNING")
                return
            reserved = self._broker_entry_payload(
                context, zone, entry_number, entry, status="PLACING", eligible=True,
                normalized_price=normalized_entry, volume=volume, sl=normalized_sl, tp=normalized_tp,
            )
            self.repository.upsert_broker_entry(reserved)
            self._log(
                "lebprime_pending_order_attempt",
                {
                    "context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number,
                    "symbol": context.mt5_symbol, "order_type": reserved["order_type"], "entry": normalized_entry,
                    "sl": normalized_sl, "tp": normalized_tp, "volume": volume,
                },
            )
            try:
                precheck = connector.precheck_order(request)
            except Exception as exc:  # e.g. connector validation: never leave the row stuck in PLACING
                precheck = {"ok": False, "reason_code": f"PRECHECK_ERROR:{exc}", "payload": {}}
            self._log(
                "lebprime_pending_order_check",
                {
                    "context": context.key,
                    "zone_id": zone.engine_zone_id,
                    "symbol": context.mt5_symbol,
                    "entry_number": entry_number,
                    "retcode": precheck.get("payload", {}).get("retcode"),
                    "comment": precheck.get("payload", {}).get("comment") or precheck.get("message") or precheck.get("reason_code"),
                },
                level="INFO" if precheck.get("ok") else "WARNING",
            )
            if not precheck.get("ok"):
                reserved.update({"broker_status": "REJECTED_BY_BROKER", "failure_reason": str(precheck.get("reason_code") or "ORDER_CHECK_FAILED"), "execution_eligible": 0, "updated_at": _utc_now().isoformat()})
                self.repository.upsert_broker_entry(reserved)
                self._execution_rejected(context, zone, payload, "REJECTED_BY_BROKER", str(precheck.get("reason_code") or "ORDER_CHECK_FAILED"), sent, connector)
                return
            try:
                result = connector.send_order(request, dry_run=False)
            except Exception as exc:
                result = {"ok": False, "reason_code": AMBIGUOUS_SEND_REASON, "error": str(exc)}
            raw_result = (result.get("details") or {}).get("result") or result.get("result") or {}
            if hasattr(raw_result, "_asdict"):
                raw_result = raw_result._asdict()
            self._log(
                "lebprime_order_send",
                {
                    "context": context.key,
                    "zone_id": zone.engine_zone_id,
                    "symbol": context.mt5_symbol,
                    "entry": label,
                    "retcode": raw_result.get("retcode") if isinstance(raw_result, dict) else getattr(raw_result, "retcode", None),
                    "order": raw_result.get("order") if isinstance(raw_result, dict) else getattr(raw_result, "order", None),
                    "deal": raw_result.get("deal") if isinstance(raw_result, dict) else getattr(raw_result, "deal", None),
                },
                level="INFO" if result.get("ok") else "ERROR",
            )
            if not result.get("ok") and result.get("reason_code") == AMBIGUOUS_SEND_REASON:
                # The reply was lost, so the order may be live. Marked "rejected" it had no owner: nothing would cancel,
                # trail or count it. The row stays PLACING; reconciliation finds the order by its unique comment, or
                # gives up after 10 minutes. Nothing is resent meanwhile.
                reserved.update({"failure_reason": "ORDER_SEND_OUTCOME_UNKNOWN", "updated_at": _utc_now().isoformat()})
                self.repository.upsert_broker_entry(reserved)
                payload["execution_status"] = "BROKER_PENDING"
                self.repository.upsert_zone(payload)
                context.last_execution_error = "ORDER_SEND_OUTCOME_UNKNOWN"
                self._log("lebprime_order_send_ambiguous", {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "error": str(result.get("error") or result.get("human_reason") or "")}, level="ERROR")
                return
            if not result.get("ok"):
                reserved.update({"broker_status": "REJECTED_BY_BROKER", "failure_reason": str(result.get("reason_code") or "ORDER_SEND_FAILED"), "execution_eligible": 0, "updated_at": _utc_now().isoformat()})
                self.repository.upsert_broker_entry(reserved)
                self._execution_rejected(context, zone, payload, "REJECTED_BY_BROKER", str(result.get("reason_code") or "ORDER_SEND_FAILED"), sent, connector)
                return
            order_id = self._order_id(result)
            sent.append((entry_number, order_id))
            payload[f"{label.lower()}_order_id"] = order_id
            reserved.update({"broker_status": "PENDING", "mt5_order_ticket": order_id, "broker_created_at": _utc_now().isoformat(), "updated_at": _utc_now().isoformat()})
            self.repository.upsert_broker_entry(reserved)
            self._log(
                "lebprime_pending_order_placed",
                {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "ticket": order_id, "symbol": context.mt5_symbol, "price": normalized_entry, "sl": normalized_sl, "tp": normalized_tp, "volume": volume},
            )
            self._record_event(context, zone.engine_zone_id, f"{label}_ORDER_SENT", payload["updated_at"], price=entry, family_id=payload["family_id"], broker_order_id=order_id, metadata={"volume": margin["volume"], "required_margin": required_margin})
        payload["execution_status"] = "BROKER_PENDING"
        self.repository.upsert_zone(payload)
        context.last_execution_error = None

    def _size_entry(self, context: LiveContext, zone: ZoneRecord, entry_number: int, entry: float, symbol_spec: dict[str, Any],
                    account: Any, reduced_risk: bool) -> tuple[dict[str, Any], dict[str, Any], float]:
        """Lot for one entry from the CURRENT account balance (used at placement and by the pending resize)."""
        equal_lots = str(context.engine.parameters.get("leg_sizing", "")) == "Entry 1 distance (equal lots)"
        sizing_entry = float(zone.entry1) if equal_lots and zone.entry1 is not None else float(entry)
        risk_price = abs(sizing_entry - float(zone.sl_price))
        trade_plan = {
            "entry_price": float(entry),
            "stop_loss": float(zone.sl_price),
            "tp1": float(zone.tp1_price),
            "tp2": float(zone.tp2_price),
            "sl_distance_pips": risk_price / max(float(symbol_spec["pip_size"]), 1e-12),
            "atr_at_entry": float(zone.atr_at_source or risk_price),
            "atr_median": float(zone.atr_at_source or risk_price),
        }
        sizing = self.risk_manager.calculate_position_size(
            account,
            trade_plan,
            symbol_spec,
            live_requested=True,
            reduced_risk=reduced_risk,
            entry_mode="limit",
            risk_adjustment=1.0 if context.engine._single_entry() else 0.5,
        )
        sizing = self._round_up_to_min_lot(context, zone, entry_number, sizing, trade_plan, symbol_spec, account)
        return sizing, trade_plan, risk_price

    @staticmethod
    def _order_id(result: dict[str, Any]) -> str:
        details = result.get("details") or result.get("payload") or {}
        raw = details.get("result") or result.get("result") or {}
        if hasattr(raw, "_asdict"):
            raw = raw._asdict()
        if isinstance(raw, dict):
            return str(raw.get("order") or raw.get("deal") or raw.get("ticket") or "")
        return str(getattr(raw, "order", None) or getattr(raw, "deal", None) or "")

    @staticmethod
    def _order_comment(zone_id: str, label: str) -> str:
        digest = hashlib.sha1(zone_id.encode("utf-8")).hexdigest()[:8].upper()
        return f"LP340-{digest}-{label}"

    def _execution_rejected(self, context: LiveContext, zone: ZoneRecord, payload: dict[str, Any], event_type: str, reason: str, sent: list[tuple[int, str]], connector: Any) -> None:
        entry_status = {
            "BLOCKED_PRECHECK": "BLOCKED_PRECHECK",
            "RISK_BLOCKED": "RISK_BLOCKED",
            "REJECTED_BY_BROKER": "REJECTED_BY_BROKER",
        }.get(event_type, "BLOCKED_PRECHECK")
        for entry_number, order_id in sent:
            if order_id:
                ok, result = connector.cancel_pending_order(order_id)
                row = self.repository.broker_entry(zone.engine_zone_id, entry_number)
                if row:
                    row.update(
                        {
                            "broker_status": "CANCELLED" if ok else "CANCEL_FAILED",
                            "broker_closed_at": _utc_now().isoformat() if ok else None,
                            "failure_reason": reason if ok else f"ROLLBACK_FAILED:{reason}",
                            "updated_at": _utc_now().isoformat(),
                        }
                    )
                    self.repository.upsert_broker_entry(row)
                self._log(
                    "lebprime_pending_order_cancelled" if ok else "lebprime_pending_order_skipped",
                    {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "ticket": order_id, "reason": f"PAIR_ROLLBACK:{reason}", "result": str(result)},
                    level="INFO" if ok else "ERROR",
                )
        for entry_number, _, entry_price in self._entry_specs(zone):
            existing_entry = self.repository.broker_entry(zone.engine_zone_id, entry_number)
            if existing_entry is None:
                self.repository.upsert_broker_entry(
                    self._broker_entry_payload(
                        context, zone, entry_number, entry_price, status=entry_status,
                        eligible=False, failure_reason=str(reason),
                    )
                )
            elif existing_entry.get("broker_status") not in {"PLACING", "PENDING", "ORDER_HISTORY", "FILLED", "CLOSED", "CANCELLED"}:
                existing_entry.update(
                    {
                        "broker_status": entry_status,
                        "failure_reason": str(reason),
                        "execution_eligible": 0,
                        "updated_at": _utc_now().isoformat(),
                    }
                )
                self.repository.upsert_broker_entry(existing_entry)
            self._log(
                "lebprime_pending_order_skipped",
                {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "reason": str(reason)},
                level="WARNING",
            )
        payload["execution_status"] = event_type
        self.repository.upsert_zone(payload)
        self._record_event(context, zone.engine_zone_id, event_type, payload["updated_at"], family_id=payload["family_id"], metadata={"reason": reason})
        context.last_execution_error = str(reason)
        self._log(
            "lebprime_pending_order_skipped",
            {"context": context.key, "zone_id": zone.engine_zone_id, "symbol": context.mt5_symbol, "reason": str(reason)},
            level="WARNING",
        )

    def _track_lifecycle(
        self,
        context: LiveContext,
        zone: ZoneRecord,
        event: ZoneEvent,
        *,
        execute: bool = True,
        historical: bool = False,
        execution_block_reason: str | None = None,
    ) -> None:
        row = self.repository.zone(zone.engine_zone_id)
        if event.event_type == "ENTRY1_ACTIVATED":
            self._log(
                "lebprime_entry1_activated",
                {
                    "context": context.key,
                    "zone_id": zone.engine_zone_id,
                    "historical": bool(historical),
                    "execution_mode": "LIVE" if self.live_requested else "DRY",
                    "execution_eligible": False,
                    "authority": "CANDLE_TOUCH_ONLY",
                },
            )
        if row is None:
            if event.event_type == "ENTRY1_ACTIVATED" and not historical:
                context.last_execution_error = "MISSING_LIFECYCLE_STATE"
                self._log(
                    "lebprime_execution_skipped",
                    {"context": context.key, "zone_id": zone.engine_zone_id, "symbol": context.mt5_symbol, "reason": "MISSING_LIFECYCLE_STATE"},
                    level="ERROR",
                )
            return
        event_type = event.event_type
        payload = self._zone_payload(context, zone, event.timestamp)
        payload.update(
            {
                "family_id": row.get("family_id"),
                "execution_primary": row.get("execution_primary", 0),
                "execution_status": row.get("execution_status", "THEORETICAL"),
                "suppressed_by_zone_id": row.get("suppressed_by_zone_id"),
                "duplicate_reason": row.get("duplicate_reason"),
                "entry1_order_id": row.get("entry1_order_id"),
                "entry2_order_id": row.get("entry2_order_id"),
                "created_at": row.get("created_at"),
            }
        )
        if event_type == "ENTRY1_ACTIVATED":
            if historical and payload["execution_primary"] and payload["execution_status"] == "PRIMARY_PENDING":
                payload["execution_status"] = "HISTORICAL_REPLAY"
            elif not historical:
                self._log(
                    "lebprime_pending_order_skipped",
                    {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": 1, "reason": "CANDLE_TOUCH_NOT_BROKER_AUTHORITY"},
                )
        elif event_type == "ENTRY2_ACTIVATED" and not historical:
            self._log(
                "lebprime_pending_order_skipped",
                {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": 2, "reason": "CANDLE_TOUCH_NOT_BROKER_AUTHORITY"},
            )
        broker_actions: list[dict[str, Any]] = []
        if not historical and payload["execution_primary"] and payload["execution_status"] not in {"DRY_RUN_PRIMARY", "HISTORICAL_REPLAY", "EXECUTION_SKIPPED", "RISK_BLOCKED", "ORDER_REJECTED", "BROKER_PENDING_NOT_PLACED"}:
            broker_actions = self._manage_broker_lifecycle(context, zone, event_type, {**payload, "stop_moved_to": event.price})
        if event_type in TRADE_EXIT_EVENTS | {"CANCELED", "EXPIRED"}:
            cancellation_confirmed = event_type not in {"CANCELED", "EXPIRED"} or all(action.get("ok", True) for action in broker_actions)
            payload["execution_status"] = ("CLOSED" if cancellation_confirmed else "CANCEL_PENDING_FAILED") if payload["execution_primary"] else payload["execution_status"]
            if payload["execution_primary"]:
                self.repository.upsert_family(
                    {
                        "family_id": payload["family_id"],
                        "logical_symbol": context.logical_symbol,
                        "side": payload["side"],
                        "zone_bottom": payload["zone_bottom"],
                        "zone_top": payload["zone_top"],
                        "primary_zone_id": zone.engine_zone_id,
                        "status": "CLOSED" if cancellation_confirmed else "ACTIVE",
                        "created_at": payload["created_at"],
                        "updated_at": event.timestamp,
                    }
                )
        self.repository.upsert_zone(payload)
        if event_type in AUDIT_EVENTS:
            broker_order_id = payload.get("entry1_order_id") if event_type == "ENTRY1_ACTIVATED" else payload.get("entry2_order_id") if event_type == "ENTRY2_ACTIVATED" else None
            self._record_event(
                context,
                zone.engine_zone_id,
                event_type,
                event.timestamp,
                price=event.price,
                family_id=payload["family_id"],
                broker_order_id=broker_order_id,
                metadata={"theoretical": not bool(payload["execution_primary"]), "historical": bool(historical), "broker_actions": broker_actions},
            )

    def _reconcile_broker_execution(self, now: datetime) -> None:
        """Reconcile pending orders, deals, and positions; MT5 fill proof is authoritative."""
        for logical_symbol in self._selected_symbols():
            entries = self.repository.broker_entries_for_symbol(logical_symbol, ("PLACING", "PENDING", "ORDER_HISTORY", "FILLED"))
            if not entries:
                continue
            try:
                connector = self._connector(logical_symbol)
                open_orders = connector.get_pending_orders() if hasattr(connector, "get_pending_orders") else []
                positions = connector.get_bot_positions() if hasattr(connector, "get_bot_positions") else []
                orders_history = connector.get_bot_order_history() if hasattr(connector, "get_bot_order_history") else []
                deals = connector.get_bot_deal_history() if hasattr(connector, "get_bot_deal_history") else []
            except Exception as exc:
                self._log("lebprime_reconcile_failed", {"symbol": logical_symbol, "error": str(exc)}, level="ERROR")
                continue
            deals = self._with_older_deals(connector, logical_symbol, entries, positions, deals, now)
            for entry in entries:
                ticket = str(entry.get("mt5_order_ticket") or "")
                comment = str(entry.get("comment") or "")
                matches = lambda item: (
                    bool(comment and str(self._item_value(item, "comment", "") or "") == comment)
                    or bool(ticket and ticket in {
                        str(self._item_value(item, "ticket", "") or ""),
                        str(self._item_value(item, "order", "") or ""),
                    })
                )
                pending = next((item for item in open_orders if matches(item)), None)
                deal = next((item for item in deals if matches(item)), None)
                history_order = self._history_order_for(entry, orders_history, matches, self._offset(connector))
                if pending is not None:
                    entry.update(
                        {
                            "broker_status": "PENDING",
                            "mt5_order_ticket": str(self._item_value(pending, "ticket", ticket) or ticket),
                            "updated_at": now.isoformat(),
                        }
                    )
                    self.repository.upsert_broker_entry(entry)
                    continue
                if deal is not None:
                    position_ticket = str(self._item_value(deal, "position_id", "") or "")
                    position = next(
                        (
                            item for item in positions
                            if str(self._item_value(item, "ticket", "") or "") == position_ticket
                            or (comment and str(self._item_value(item, "comment", "") or "") == comment)
                        ),
                        None,
                    )
                    previous = entry.get("broker_status")
                    entry.update(
                        {
                            "broker_status": "FILLED",
                            "mt5_order_ticket": ticket or str(self._item_value(deal, "order", "") or ""),
                            "mt5_deal_ticket": str(self._item_value(deal, "ticket", "") or ""),
                            "mt5_position_ticket": position_ticket or str(self._item_value(position, "ticket", "") or ""),
                            "broker_filled_at": entry.get("broker_filled_at") or self._broker_time(deal, now, self._offset(connector)),
                            "volume": self._item_value(deal, "volume", entry.get("volume")),
                            "updated_at": now.isoformat(),
                            "failure_reason": None,
                        }
                    )
                    self.repository.upsert_broker_entry(entry)
                    self.repository.set_zone_execution_status(str(entry["zone_id"]), "ACTIVE", now.isoformat())
                    if previous != "FILLED":
                        context = self.contexts.get(str(entry["context_key"]))
                        if context is not None:
                            context.realtime_activations += 1
                            event_type = f"ENTRY{entry['entry_number']}_ACTIVATED"
                            self._record_event(
                                context, str(entry["zone_id"]), event_type, entry["broker_filled_at"],
                                price=float(self._item_value(deal, "price", entry.get("normalized_price")) or entry.get("normalized_price") or 0.0),
                                broker_order_id=entry["mt5_order_ticket"],
                                metadata={"broker_confirmed": True, "deal_ticket": entry["mt5_deal_ticket"], "position_ticket": entry["mt5_position_ticket"], "volume": entry["volume"]},
                            )
                        self._log(
                            "lebprime_pending_order_filled",
                            {
                                "zone_id": entry["zone_id"], "entry_number": entry["entry_number"],
                                "order_ticket": entry["mt5_order_ticket"], "deal_ticket": entry["mt5_deal_ticket"],
                                "position_ticket": entry["mt5_position_ticket"], "requested_price": entry["entry_price"],
                                "fill_price": self._item_value(deal, "price", entry.get("normalized_price")),
                            },
                        )
                    exit_deal = next(
                        (
                            item for item in deals
                            if position_ticket
                            and str(self._item_value(item, "position_id", "") or "") == position_ticket
                            and int(self._item_value(item, "entry", 0) or 0) in {1, 2, 3}
                        ),
                        None,
                    )
                    if position is None and exit_deal is not None:
                        entry.update({"broker_status": "CLOSED", "broker_closed_at": self._broker_time(exit_deal, now, self._offset(connector)), "updated_at": now.isoformat()})
                        self.repository.upsert_broker_entry(entry)
                        self._log("lebprime_broker_position_closed", {"zone_id": entry["zone_id"], "entry_number": entry["entry_number"], "position_ticket": position_ticket, "deal_ticket": str(self._item_value(exit_deal, "ticket", "") or "")})
                    continue
                if history_order is None and entry.get("broker_status") == "PLACING" and not ticket:
                    updated = pd.to_datetime(entry.get("updated_at"), utc=True, errors="coerce")
                    if not pd.isna(updated) and pd.Timestamp(now) - updated > pd.Timedelta(minutes=10):
                        entry.update({"broker_status": "NOT_PLACED", "failure_reason": "PLACING_TIMEOUT_NO_BROKER_ORDER", "execution_eligible": 0, "updated_at": now.isoformat()})
                        self.repository.upsert_broker_entry(entry)
                        self._log("lebprime_placing_timeout", {"zone_id": entry["zone_id"], "entry_number": entry["entry_number"]}, level="WARNING")
                    continue
                if history_order is not None and entry.get("broker_status") in {"PLACING", "PENDING", "ORDER_HISTORY"}:
                    state = self._item_value(history_order, "state")
                    cancelled_states = {
                        getattr(getattr(connector, "mt5", None), "ORDER_STATE_CANCELED", -9991),
                        getattr(getattr(connector, "mt5", None), "ORDER_STATE_EXPIRED", -9992),
                        getattr(getattr(connector, "mt5", None), "ORDER_STATE_REJECTED", -9993),
                    }
                    entry["broker_status"] = "CANCELLED" if state in cancelled_states else "ORDER_HISTORY"
                    entry["broker_closed_at"] = now.isoformat() if entry["broker_status"] == "CANCELLED" else entry.get("broker_closed_at")
                    entry["updated_at"] = now.isoformat()
                    self.repository.upsert_broker_entry(entry)

    def _with_older_deals(self, connector: Any, logical_symbol: str, entries: list[dict[str, Any]], positions: list[Any], deals: list[Any], now: datetime) -> list[Any]:
        """Add the deals of rows that are still FILLED here but are gone at the broker and older than the normal history.

        Two USTEC buys closed by hand on 27 Nov 2026 (46184181, 46265146) kept showing as open: the close was not
        recognised at the time, and after 30 days their deals had left the history that is read. Asked once an hour per
        market, and only while such a row exists. The row is closed from the broker's own exit deal, never assumed."""
        open_tickets = {str(self._item_value(item, "ticket", "") or "") for item in positions}
        known = {str(self._item_value(item, "position_id", "") or "") for item in deals}
        missing = [entry for entry in entries if entry.get("broker_status") == "FILLED" and entry.get("mt5_position_ticket")
                   and str(entry["mt5_position_ticket"]) not in open_tickets | known]
        filled = [at for at in (pd.to_datetime(entry.get("broker_filled_at"), utc=True, errors="coerce") for entry in missing) if not pd.isna(at)]
        if not filled or not hasattr(connector, "get_bot_deal_history"):
            return deals
        tried: dict[str, datetime] = self.__dict__.setdefault("_older_deals_tried", {})
        last = tried.get(logical_symbol)
        if last is not None and (now - last).total_seconds() < 3600:
            return deals
        tried[logical_symbol] = now
        wanted = {str(entry["mt5_position_ticket"]) for entry in missing}
        try:
            older = connector.get_bot_deal_history(lookback_days=(pd.Timestamp(now) - min(filled)).days + 3)
        except Exception as exc:
            self._log("lebprime_reconcile_failed", {"symbol": logical_symbol, "error": str(exc), "stage": "older_deals"}, level="WARNING")
            return deals
        return list(deals) + [item for item in older or [] if str(self._item_value(item, "position_id", "") or "") in wanted]

    def _history_order_for(self, entry: dict[str, Any], orders_history: list[Any], matches: Callable[[Any], bool], offset: int) -> Any | None:
        """The finished order of THIS row. A re-placed zone reuses its order comment, so an older cancelled order of
        the same zone matches by comment too and used to mark the new, live order CANCELLED."""
        found = [item for item in orders_history if matches(item)]
        ticket = str(entry.get("mt5_order_ticket") or "")
        if ticket:
            return next((item for item in found if ticket in {str(self._item_value(item, "ticket", "") or ""), str(self._item_value(item, "order", "") or "")}), None)
        sent = pd.to_datetime(entry.get("updated_at"), utc=True, errors="coerce")
        for item in found:
            raw = self._item_value(item, "time_setup_msc") or self._item_value(item, "time_setup")
            if raw is None or pd.isna(sent):
                return item
            setup = pd.Timestamp(self._broker_time({"time": raw}, _utc_now(), offset))
            if setup >= sent - pd.Timedelta(seconds=60):
                return item
        return None

    # ------------------------------------------------------------------ order guards (risk, rollover, hours)
    def _min_sl_price(self, context: LiveContext, symbol_spec: dict[str, Any]) -> float:
        """Smallest broker stop distance (price) the strategy accepts for this symbol.

        ``lebprime_v3_4_0.min_sl_by_symbol`` ({"XAUUSD": 3.0, ...}, price units) wins; otherwise the legacy
        ``exit.sl_min_pips`` x pip (30 pips) that the connector used to enforce with an exception."""
        configured = self._strategy_config().get("min_sl_by_symbol", {})
        if isinstance(configured, dict):
            for key in (context.logical_symbol, context.mt5_symbol):
                if configured.get(key) not in (None, ""):
                    return float(configured[key])
        pip = float(symbol_spec.get("pip_size") or 0.0)
        return float(self.config.get("exit", {}).get("sl_min_pips", 0.0) or 0.0) * pip

    @staticmethod
    def _ny(now: datetime) -> datetime:
        return now.astimezone(ZoneInfo("America/New_York"))

    def _rollover_reason(self, now: datetime) -> str | None:
        """Daily rollover (16:30-18:15 New York) and weekend (Fri 16:30 to Sun 18:15 New York) windows.

        When Friday is a US holiday or closes early the weekend starts before that last close
        (``services.market_holidays``; ``rollover_guard.us_holidays: false`` turns this off).

        Spreads widen and prices gap there; resting limits fill on bad prices (11/11 exits 21:45-23:30 UTC lost in
        the 30 Nov - 4 Dec week). The daily window used to start at 16:45; on 9 Dec 2026 six index limits filled at
        16:40 New York (21:40 UTC) in the pre-close spike and stopped out within 10 s for -6.7R, so it now starts at
        16:30. New York time follows US daylight saving like the broker's server."""
        cfg = self._strategy_config().get("rollover_guard", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        if not bool(cfg.get("enabled", True)):
            return None
        ny = self._ny(now)
        minute = ny.hour * 60 + ny.minute
        start = int(cfg.get("daily_start_ny_minute", 16 * 60 + 30))
        end = int(cfg.get("daily_end_ny_minute", 18 * 60 + 15))
        friday = int(cfg.get("friday_start_ny_minute", 16 * 60 + 30))
        weekday = ny.weekday()  # Mon 0 .. Sun 6
        if weekday == 5 or (weekday == 6 and minute < end):
            return "WEEKEND_GUARD"
        if weekday < 5:
            if not bool(cfg.get("us_holidays", True)):
                day, start_minute = ny.date() + timedelta(days=4 - weekday), friday
            else:
                # 24 Dec 2026: gold closed Thursday 13:45 until Sunday, but the weekend rule waited for Friday 16:30, so
                # trades and orders were carried over a three-day gap and closed at the Sunday reopen.
                day, start_minute = weekend_start(ny, friday)
            if (ny.date(), minute) >= (day, start_minute):
                return "WEEKEND_GUARD"
        if start <= minute < end:
            return "ROLLOVER_GUARD"
        if self._holiday_window(ny, cfg) is not None:
            return "ROLLOVER_GUARD"
        return None

    @staticmethod
    def _holiday_window(ny: datetime, cfg: dict[str, Any]) -> dict[str, Any] | None:
        """``rollover_guard.holiday_windows`` (default none): early closes and holidays, in New York time:
        [{"start": "2026-12-31T16:00", "end": "2027-01-03T18:15", "close_positions": false}]. Resting orders are pulled
        at the start, while the market still accepts the cancel, and re-placed after the end."""
        local = ny.replace(tzinfo=None)
        for item in cfg.get("holiday_windows") or []:
            try:
                if datetime.fromisoformat(str(item["start"])) <= local < datetime.fromisoformat(str(item["end"])):
                    return item
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def _trade_hours_reason(self, now: datetime) -> str | None:
        """Optional ``lebprime_v3_4_0.trade_hours_utc`` = {"start": 7, "end": 21}: no orders outside it."""
        cfg = self._strategy_config().get("trade_hours_utc")
        if not isinstance(cfg, dict):
            return None
        hour = now.astimezone(timezone.utc).hour
        start, end = int(cfg.get("start", 0)), int(cfg.get("end", 24))
        inside = start <= hour < end if start <= end else (hour >= start or hour < end)
        return None if inside else "OUTSIDE_TRADE_HOURS"

    def _new_order_block_reason(self, context: LiveContext, zone: ZoneRecord, now: datetime) -> str | None:
        side = "BUY" if zone.side == "DEMAND" else "SELL"
        sides = self._strategy_config().get("sides_by_symbol", {})
        if isinstance(sides, dict):
            allowed = sides.get(context.logical_symbol) or sides.get(context.mt5_symbol)
            if allowed and str(allowed).upper() not in {"BOTH", side}:
                return f"SIDE_DISABLED:{side}"
        if not self.risk_guard.get("computed"):
            self._refresh_risk_guard(now)
            if not self.risk_guard.get("computed"):
                return RISK_STATE_REASON   # limits unknown (broker unreadable since the start): no new order yet
        if self.risk_guard.get("blocked"):
            return "RISK_" + ",".join(self.risk_guard.get("reasons") or ["LIMIT"])
        return self._rollover_reason(now) or self._trade_hours_reason(now)

    def _refresh_risk_guard(self, now: datetime) -> None:
        """Daily / weekly loss limits and a loss-streak pause, computed from the broker's own deal history.

        The legacy risk state was never fed by this strategy (daily_pnl 0, consecutive_losses 0 all week), so no
        limit could ever fire. Broker deals are the source of truth and survive restarts.
        Config ``lebprime_v3_4_0.risk_limits``: daily_loss_pct (6), weekly_loss_pct (12), max_consecutive_losses
        (6), loss_streak_pause_minutes (120), loss_streak_daily_reset (false), include_floating_loss (false).
        Blocks NEW orders only; open trades keep their stops."""
        cfg = self._strategy_config().get("risk_limits", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        symbols = self._selected_symbols()
        if not symbols:
            return
        try:
            connector = self._connector(symbols[0])
            deals = connector.get_bot_deal_history() if hasattr(connector, "get_bot_deal_history") else []
            account = connector.get_account_info() if hasattr(connector, "get_account_info") else None
        except Exception as exc:
            self._log("lebprime_risk_guard_failed", {"error": str(exc)}, level="ERROR")
            return
        balance = float(getattr(account, "balance", 0.0) or 0.0)
        if balance <= 0:
            # A dropped login reads as balance 0. 23 Dec 22:05: that lifted an active daily loss limit. Keep the last answer.
            self._log("lebprime_risk_guard_failed", {"error": "account balance unavailable", "kept": dict(self.risk_guard)}, level="ERROR")
            return
        offset = self._offset(connector)
        closed: dict[str, dict[str, Any]] = {}
        for deal in deals or []:
            position = str(self._item_value(deal, "position_id", "") or "")
            if not position:
                continue
            row = closed.setdefault(position, {"pnl": 0.0, "closed_at": None})
            row["pnl"] += sum(float(self._item_value(deal, key, 0.0) or 0.0) for key in ("profit", "commission", "swap", "fee"))
            if int(self._item_value(deal, "entry", 0) or 0) in {1, 3}:
                at = pd.Timestamp(self._broker_time(deal, now, offset))
                row["closed_at"] = at if row["closed_at"] is None else max(row["closed_at"], at)
        trades = sorted((row for row in closed.values() if row["closed_at"] is not None), key=lambda row: row["closed_at"])
        today = pd.Timestamp(now).tz_convert("UTC").normalize()
        week = today - pd.Timedelta(days=today.weekday())
        day_pnl = sum(row["pnl"] for row in trades if row["closed_at"] >= today)
        week_pnl = sum(row["pnl"] for row in trades if row["closed_at"] >= week)
        max_streak = int(cfg.get("max_consecutive_losses", 6))
        streak, pause_until = self._loss_streak(trades, max_streak, pd.Timedelta(minutes=int(cfg.get("loss_streak_pause_minutes", 120))),
                                                daily_reset=bool(cfg.get("loss_streak_daily_reset", False)), today=today)
        floating = 0.0
        if bool(cfg.get("include_floating_loss", False)):
            # Optional: count what the open positions are losing right now (an open gain never offsets a loss).
            floating = min(0.0, float(getattr(account, "equity", balance) or balance) - balance)
        reasons: list[str] = []
        day_start, week_start = balance - day_pnl, balance - week_pnl
        if day_start > 0 and -(day_pnl + floating) / day_start * 100.0 >= float(cfg.get("daily_loss_pct", 6.0)):
            reasons.append("DAILY_LOSS_LIMIT")
        if week_start > 0 and -(week_pnl + floating) / week_start * 100.0 >= float(cfg.get("weekly_loss_pct", 12.0)):
            reasons.append("WEEKLY_LOSS_LIMIT")
        if pause_until is not None and pd.Timestamp(now) < pause_until:
            reasons.append("LOSS_STREAK_PAUSE")
        previous = bool(self.risk_guard.get("blocked"))
        self.risk_guard = {
            "blocked": bool(reasons), "reasons": reasons, "day_pnl": round(day_pnl, 2), "week_pnl": round(week_pnl, 2),
            "consecutive_losses": streak, "balance": balance, "updated_at": now.isoformat(), "computed": True,
            "floating_loss": round(floating, 2), "loss_streak_pause_until": pause_until.isoformat() if pause_until is not None else None,
        }
        self.risk_state["lebprime_risk"] = dict(self.risk_guard)
        if bool(reasons) != previous:
            self._log("lebprime_risk_guard_changed", dict(self.risk_guard), level="ERROR" if reasons else "WARNING")

    @staticmethod
    def _loss_streak(trades: list[dict[str, Any]], limit: int, pause: pd.Timedelta, *, daily_reset: bool, today: pd.Timestamp) -> tuple[int, pd.Timestamp | None]:
        """(losses in a row now, end of the pause). The trades are walked in closing order, so a pause that has
        started runs its full time: a winner closing during it used to reset the count and lift the pause at once."""
        streak, pause_until = 0, None
        for row in trades:
            if daily_reset and row["closed_at"] < today:
                continue
            streak = streak + 1 if row["pnl"] < 0 else 0
            if limit > 0 and streak >= limit:
                pause_until = row["closed_at"] + pause
        return streak, pause_until

    def _apply_order_window_guards(self, now: datetime) -> None:
        """Cancel resting LIMITs during the rollover / weekend window, outside trade hours, or past
        ``lebprime_v3_4_0.max_pending_minutes`` (age since the order was placed). Open positions are closed
        once the weekend window starts (``rollover_guard.close_positions_before_weekend``, default on)."""
        window = self._rollover_reason(now) or self._trade_hours_reason(now)
        cfg = self._strategy_config().get("rollover_guard", {})
        holiday = self._holiday_window(self._ny(now), cfg if isinstance(cfg, dict) else {}) if window else None
        if window == "WEEKEND_GUARD" or bool((holiday or {}).get("close_positions")):
            self._close_positions_before_weekend(now)
        if not window and self.risk_guard.get("blocked") and self._cancel_pending_when_blocked():
            window = RISK_GUARD_REASON
        max_age = int(self._strategy_config().get("max_pending_minutes", 0) or 0)
        if not window and max_age <= 0:
            return
        for logical_symbol in self._selected_symbols():
            context = next((item for item in self.contexts.values() if item.logical_symbol == logical_symbol), None)
            for entry in self.repository.broker_entries_for_symbol(logical_symbol, ("PENDING",)):
                if not entry.get("mt5_order_ticket"):
                    continue
                reason = window
                if not reason and max_age > 0:
                    placed = pd.to_datetime(entry.get("broker_created_at"), utc=True, errors="coerce")
                    if not pd.isna(placed) and pd.Timestamp(now) - placed >= pd.Timedelta(minutes=max_age):
                        reason = "PENDING_EXPIRED"
                if reason:
                    owner = self.contexts.get(str(entry.get("context_key"))) or context
                    if owner is not None:
                        self._cancel_broker_entry(owner, SimpleZone(str(entry["zone_id"])), entry, reason)

    def _cancel_pending_when_blocked(self) -> bool:
        """``risk_limits.cancel_pending_when_blocked`` (default false): when a daily / weekly loss limit or the loss-streak
        pause blocks new orders, also pull the resting LIMITs (they kept filling while blocked on 16 Dec 2026:
        15 fills, about -$190). They are re-placed by the restore loop once the limit clears."""
        cfg = self._strategy_config().get("risk_limits", {})
        return bool(cfg.get("cancel_pending_when_blocked", False)) if isinstance(cfg, dict) else False

    def _market_closed_backoff_seconds(self) -> float:
        cfg = self._strategy_config().get("rollover_guard", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        return max(0.0, float(cfg.get("market_closed_backoff_minutes", 15) or 0) * 60.0)

    @staticmethod
    def _is_market_closed_result(result: Any) -> bool:
        """True for MT5 TRADE_RETCODE_MARKET_CLOSED (10018) or a "Market closed" reply / error."""
        retcode = result.get("retcode") if isinstance(result, dict) else getattr(result, "retcode", None)
        try:
            if retcode is not None and int(retcode) == MARKET_CLOSED_RETCODE:
                return True
        except (TypeError, ValueError):
            pass
        return "market closed" in str(result).lower()

    def _quote_stamp(self, logical_symbol: str) -> Any:
        tick = self._live_tick(self._connector(logical_symbol))
        return None if tick is None else (self._item_value(tick, "time_msc") or self._item_value(tick, "time"))

    def _market_closed_wait(self, logical_symbol: str, now: datetime | None = None) -> bool:
        """True while ``logical_symbol`` is in its market-closed back-off: send nothing to the broker.

        A quote newer than the one at the refusal means the market has reopened and ends the wait at once, so stale
        orders are pulled in the first seconds after the Sunday open and not up to 15 minutes into it."""
        state = self._market_closed.get(logical_symbol)
        if state is None or (now or _utc_now()) >= state["until"]:
            return False
        stamp = self._quote_stamp(logical_symbol)
        return stamp is None or stamp == state["quote"]

    def _note_market_closed(self, logical_symbol: str, action: str, ticket: str, now: datetime | None = None) -> None:
        """Back off after the broker refused with "market closed" (logged once per closed spell, not every cycle)."""
        first = logical_symbol not in self._market_closed
        until = (now or _utc_now()) + timedelta(seconds=self._market_closed_backoff_seconds())
        self._market_closed[logical_symbol] = {"until": until, "quote": self._quote_stamp(logical_symbol)}
        if first:
            self._log("lebprime_market_closed_backoff", {"symbol": logical_symbol, "action": action, "ticket": ticket, "retry_after": until.isoformat()}, level="WARNING")

    def _note_market_open(self, logical_symbol: str) -> None:
        if self._market_closed.pop(logical_symbol, None) is not None:
            self._log("lebprime_market_closed_backoff_cleared", {"symbol": logical_symbol})

    def _close_positions_before_weekend(self, now: datetime | None = None) -> int:
        """Close the bot's open positions when the weekend window starts (Fri 16:30 New York, earlier before a holiday).

        The pending-order guard never touched positions, so a fill shortly before the weekend stayed open over the
        weekend gap with only its broker SL (XAUUSD 48193960, filled Fri 11 Dec 21:28 UTC). The risk config's
        ``weekend_protection.close_open_positions`` was not read by this strategy path. Only positions with this
        bot's magic number are closed; each close is logged."""
        cfg = self._strategy_config().get("rollover_guard", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        if not bool(cfg.get("close_positions_before_weekend", True)):
            return 0
        closed = 0
        seen: set[str] = set()
        for logical_symbol in self._selected_symbols():
            if self._market_closed_wait(logical_symbol, now):
                continue
            try:
                connector = self._connector(logical_symbol)
                positions = connector.get_bot_positions() if hasattr(connector, "get_bot_positions") else []
            except Exception as exc:
                self._log("lebprime_weekend_close_failed", {"symbol": logical_symbol, "error": str(exc)}, level="ERROR")
                continue
            for position in positions or []:
                ticket = str(self._item_value(position, "ticket", "") or "")
                if not ticket or ticket in seen:
                    continue
                seen.add(ticket)
                if hasattr(connector, "get_tick") and self._live_tick(connector) is None:
                    # No live quote: already closed (the bot was started on a Saturday or a holiday). The close would
                    # only be refused, every cycle; the broker stop still protects the position.
                    self._note_market_closed(logical_symbol, "weekend_close", ticket, now)
                    break
                try:
                    ok, result = connector.close_position(self._item_value(position, "ticket", ticket), comment="LP340-WEEKEND")
                except Exception as exc:
                    ok, result = False, exc
                if not ok and self._is_market_closed_result(result):
                    self._note_market_closed(logical_symbol, "weekend_close", ticket, now)
                    break
                if ok:
                    self._note_market_open(logical_symbol)
                closed += int(bool(ok))
                self._log("lebprime_weekend_close", {"symbol": logical_symbol, "ticket": ticket, "ok": bool(ok), "result": str(result)}, level="WARNING" if ok else "ERROR")
        return closed

    def _restore_window_cancelled_zones(self, now: datetime) -> int:
        """Re-place zones whose order the rollover / weekend / trade-hours window cancelled or skipped.

        Before 8 Dec 2026 every resting LIMIT cancelled at 21:45 UTC (16:45 New York) stayed off the broker for
        good, and zones created inside the window were never sent, although the engine still held them
        untouched. A zone qualifies only while the engine has neither activated nor ended it (the engine
        activates a buy on a bid touch, before the ask can reach the limit, so an untouched zone was never
        filled) and while it is younger than ``max_pending_minutes`` when that is set. The normal guarded
        placement path then repeats every admission, duplicate, risk and price check."""
        if self._rollover_reason(now) or self._trade_hours_reason(now) or self.risk_guard.get("blocked"):
            return 0
        tried: dict[str, datetime] = self.__dict__.setdefault("_window_restore_tried", {})
        max_age = int(self._strategy_config().get("max_pending_minutes", 0) or 0)
        restored = 0
        for context in self.contexts.values():
            if not context.bootstrapped or context.status != "HEALTHY" or context.refused_since is not None:
                continue   # refused candles: the engine does not know whether price has already touched its zones
            for zone in context.engine.zones():
                if zone.terminal_state or zone.activated_bar_index is not None:
                    continue
                entries = self.repository.broker_entries_for_zone(zone.engine_zone_id)
                if not entries or not all(self._window_restorable(entry) for entry in entries):
                    continue
                last = tried.get(zone.engine_zone_id)
                if last is not None and (now - last).total_seconds() < WINDOW_RESTORE_RETRY_SECONDS:
                    continue
                if max_age > 0:
                    created = pd.to_datetime(zone.limit_created_time, utc=True, errors="coerce")
                    if not pd.isna(created) and pd.Timestamp(now) - created >= pd.Timedelta(minutes=max_age):
                        continue
                tried[zone.engine_zone_id] = now
                before = [dict(entry) for entry in entries]
                for entry in entries:
                    old_ticket = str(entry.get("mt5_order_ticket") or "")
                    entry.update({"broker_status": "NOT_PLACED", "mt5_order_ticket": None, "execution_eligible": 1, "historical": 0,
                                  "failure_reason": f"{WINDOW_RESTORE_PREFIX}{old_ticket}", "updated_at": now.isoformat()})
                    self.repository.upsert_broker_entry(entry)
                row = self.repository.zone(zone.engine_zone_id) or self._zone_payload(context, zone, now.isoformat())
                row["execution_status"] = "PRIMARY_PENDING"
                row["updated_at"] = now.isoformat()
                self.repository.upsert_zone(row)
                self._log("lebprime_window_restore", {"context": context.key, "zone_id": zone.engine_zone_id})
                try:
                    self._execute_primary(context, zone, row)
                except Exception as exc:   # e.g. the broker did not answer: put the rows back and go on with the next zone
                    self._log("lebprime_window_restore_failed", {"context": context.key, "zone_id": zone.engine_zone_id, "error": str(exc)}, level="ERROR")
                self._keep_restorable(before)
                restored += 1
        return restored

    def _keep_restorable(self, before: list[dict[str, Any]]) -> None:
        """An order that was resting before the bot cancelled it stays restorable while only a passing condition blocks
        it (wide spread, balance, margin, a loss limit, no broker answer). Those refusals used to be final, so one
        wide spread at the 23:15 UTC restore lost the order for good; a RISK_RESIZE cancel never came back."""
        for old in before:
            fresh = self.repository.broker_entry(str(old["zone_id"]), int(old["entry_number"]))
            if fresh is None or fresh.get("mt5_order_ticket") or not str(old.get("failure_reason") or "").startswith(WINDOW_CANCEL_PREFIX):
                continue
            reason = str(fresh.get("failure_reason") or "")
            unsent = fresh.get("broker_status") == "NOT_PLACED" and reason.startswith(WINDOW_RESTORE_PREFIX)
            blocked = fresh.get("broker_status") in {"BLOCKED_PRECHECK", "RISK_BLOCKED"} and self._is_transient_block(reason)
            if unsent or blocked:
                fresh.update({"broker_status": "CANCELLED", "mt5_order_ticket": old.get("mt5_order_ticket"), "broker_closed_at": old.get("broker_closed_at"),
                              "failure_reason": old["failure_reason"], "updated_at": _utc_now().isoformat()})
                self.repository.upsert_broker_entry(fresh)

    @staticmethod
    def _is_transient_block(reason: str) -> bool:
        return reason in RESTORABLE_REASONS | TRANSIENT_BLOCKS or reason.startswith(("RISK_", "volume_below_min"))

    def _retry_transient_blocks(self) -> bool:
        """``lebprime_v3_4_0.retry_transient_blocks`` (default false): also re-try a NEW zone whose first order was refused
        for a passing reason. More orders than today, so it is a choice and not a fix."""
        return bool(self._strategy_config().get("retry_transient_blocks", False))

    def _window_restorable(self, entry: dict[str, Any]) -> bool:
        reason = str(entry.get("failure_reason") or "")
        status = entry.get("broker_status")
        if status == "CANCELLED":
            if reason.startswith(WINDOW_CANCEL_PREFIX):
                return True
            # Rows cancelled before the reason was recorded: a cancel confirmed inside a window was that window's.
            closed = pd.to_datetime(entry.get("broker_closed_at"), utc=True, errors="coerce")
            return not reason and not pd.isna(closed) and self._rollover_reason(closed.to_pydatetime()) is not None
        if entry.get("mt5_order_ticket"):
            return False
        if status in {"BLOCKED_PRECHECK", "RISK_BLOCKED"} and self._retry_transient_blocks() and self._is_transient_block(reason):
            return True
        return status == "BLOCKED_PRECHECK" and reason in RESTORABLE_REASONS

    # ------------------------------------------------------------------ orphaned broker orders / positions
    def _engine_owned_zones(self) -> dict[str, dict[str, ZoneRecord]]:
        """Zones each healthy, bootstrapped context still manages (no terminal state), keyed by context."""
        owned: dict[str, dict[str, ZoneRecord]] = {}
        for key, context in self.contexts.items():
            if not context.bootstrapped or context.status != "HEALTHY":
                continue
            owned[key] = {zone.engine_zone_id: zone for zone in context.engine.zones()}
        return owned

    @staticmethod
    def _timeframe_minutes(timeframe: str) -> int:
        text = str(timeframe or "").upper()
        if text[1:].isdigit() and text[:1] in ("M", "H"):
            return max(1, int(text[1:])) * (60 if text.startswith("H") else 1)
        return 1

    def _orphan_trail_stop(self, context: LiveContext, side: str, fill: float, original_sl: float, fill_time: pd.Timestamp) -> tuple[float | None, dict[str, Any]]:
        """The protective stop the Trail exit would hold now, from closed candles since the fill only.

        Mirrors LebPrimeEngine._manage_trail (break-even trigger, trail start in R, ATR / Distance R /
        Candle swing). Stateless: recomputed every scan from the context's closed candles."""
        params = context.engine.parameters
        demand = side == "BUY"
        direction = 1.0 if demand else -1.0
        risk = abs(fill - original_sl)
        info: dict[str, Any] = {"risk": risk}
        if risk <= 0.0:
            return None, info
        bar_start = fill_time - pd.Timedelta(minutes=self._timeframe_minutes(context.timeframe))
        bars = [bar for bar in context.engine._bars if pd.Timestamp(bar.timestamp) > bar_start]
        if not bars:
            return None, info
        reached = [bar.high if demand else bar.low for bar in bars]
        if bool(params.get("mfe_from_fill_close", False)) and pd.Timestamp(bars[0].timestamp) <= fill_time:
            reached[0] = bars[0].close   # the rest of the fill candle's range may have traded before the fill
        best = max(reached) if demand else min(reached)
        mfe_r = ((best - fill) if demand else (fill - best)) / risk
        info.update({"best_price": best, "mfe_r": round(mfe_r, 4), "bars_since_fill": len(bars)})
        level: float | None = None
        be_r = float(params.get("be_trigger_r", 0.0) or 0.0)
        if be_r > 0.0 and mfe_r >= be_r:
            level = fill + direction * float(params.get("be_lock_r", 0.0) or 0.0) * risk
        start = float(params.get("trail_start_r", 0.0) or 0.0)
        if start > 0.0 and mfe_r >= start:
            mode = str(params.get("trail_mode", "Distance R"))
            if mode == "ATR":
                atr = float(context.engine._atr(14) or 0.0)
                info["atr"] = atr
                trail = best - direction * float(params.get("trail_atr_mult", 2.0)) * atr
            elif mode == "Candle swing":
                n = max(1, int(params.get("trail_swing_bars", 3)))
                recent = context.engine._bars[-n:]
                trail = min(bar.low for bar in recent) if demand else max(bar.high for bar in recent)
            else:
                trail = best - direction * float(params.get("trail_distance_r", 1.0)) * risk
            if level is None or (trail - level) * direction > 0:
                level = trail
        return level, info

    # ------------------------------------------------------------------ total-risk cap / one order per price area
    def _risk_cap_config(self) -> dict[str, Any]:
        """``lebprime_v3_4_0.risk_cap``: {"enabled": true, "max_total_risk_pct": 15, "price_area_enabled": true,
        "price_area_r": 1.0, "scope": "open"}. Defaults apply when the block is missing.
        ``scope`` "open" (default since 15 Dec 2026): only OPEN positions count toward the cap - resting orders never
        block a new order; a pending order that would take open risk past the cap if it filled now is cancelled
        (and re-placed by the restore loop when room frees). "open_and_pending" = the PR 29 rule (every resting
        order counts)."""
        cfg = self._strategy_config().get("risk_cap", {})
        cfg = cfg if isinstance(cfg, dict) else {}
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "max_total_risk_pct": float(cfg.get("max_total_risk_pct", exposure_rules.DEFAULT_MAX_TOTAL_RISK_PCT)),
            "price_area_enabled": bool(cfg.get("price_area_enabled", True)),
            "price_area_r": float(cfg.get("price_area_r", exposure_rules.DEFAULT_PRICE_AREA_R)),
            "scope": "open_and_pending" if str(cfg.get("scope", "open")).strip().lower() == "open_and_pending" else "open",
            # Anti-stacking (16 Dec 2026, all off by default): at most N orders + positions per symbol and side;
            # price area = the larger of the new order's and the existing order's own area ("max") instead of the
            # new order's only ("own"); ceiling on the total risk of resting orders (% of balance).
            "max_orders_per_side": int(cfg.get("max_orders_per_side", 0) or 0),
            "price_area_mode": "max" if str(cfg.get("price_area_mode", "own")).strip().lower() == "max" else "own",
            "max_pending_risk_pct": float(cfg.get("max_pending_risk_pct", 0) or 0),
            # With the resting-risk ceiling on, a new order nearer to price (in stop-widths) than resting ones may
            # cancel the furthest of them to fit, so stale far orders cannot freeze the bot (default on).
            "pending_make_room": bool(cfg.get("pending_make_room", True)),
        }

    def _account_exposures(self) -> list[exposure_rules.Exposure]:
        """The bot's open positions and pending orders on every traded symbol (broker truth). Raises on broker errors."""
        exposures: list[exposure_rules.Exposure] = []
        seen: set[tuple[str, str, str]] = set()
        for logical_symbol in self._selected_symbols():
            connector = self._connector(logical_symbol)
            spec = connector.get_symbol_spec()
            symbol = str(spec.get("symbol") or getattr(connector, "symbol", logical_symbol))
            for kind, method in (("POSITION", "get_bot_positions"), ("PENDING", "get_pending_orders")):
                if not hasattr(connector, method):
                    continue
                for item in getattr(connector, method)() or []:
                    found = exposure_rules.make_exposure(symbol, kind, item, spec)
                    if (kind, symbol, found.ticket) in seen:
                        continue
                    seen.add((kind, symbol, found.ticket))
                    exposures.append(found)
        return exposures

    def _exposure_block_reason(self, context: LiveContext, zone: ZoneRecord, entry_number: int, direction: str, entry: float,
                               broker_stop: float, volume: float, symbol_spec: dict[str, Any], account: Any) -> str | None:
        """Why a new order must not go to the broker now (``RISK_CAP`` / ``PRICE_AREA_TAKEN`` /
        ``EXPOSURE_UNAVAILABLE``), or None. Checked after sizing, with the order's real volume and broker stop."""
        cfg = self._risk_cap_config()
        stacking = cfg["max_orders_per_side"] > 0 or cfg["max_pending_risk_pct"] > 0
        if not cfg["enabled"] and not cfg["price_area_enabled"] and not stacking:
            return None
        side = "BUY" if direction == "LONG" else "SELL"
        symbol = str(symbol_spec.get("symbol") or context.mt5_symbol)
        base = {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "symbol": symbol, "side": side, "entry": entry}
        try:
            exposures = self._account_exposures()
        except Exception as exc:  # fail closed: without the broker's book the cap cannot be checked
            self._log("lebprime_exposure_blocked", {**base, "reason": "EXPOSURE_UNAVAILABLE", "error": str(exc)}, level="WARNING")
            return "EXPOSURE_UNAVAILABLE"
        own = {self._order_comment(zone.engine_zone_id, label) for label in ("ENTRY1", "ENTRY2")}
        if cfg["max_orders_per_side"] > 0:
            count = exposure_rules.side_count(exposures, symbol, side, own)
            if count >= cfg["max_orders_per_side"]:
                self._log("lebprime_side_limit_blocked", {**base, "reason": "SIDE_LIMIT", "existing": count, "max_orders_per_side": cfg["max_orders_per_side"]}, level="WARNING")
                return "SIDE_LIMIT"
        if cfg["price_area_enabled"] and zone.sl_price is not None:
            planned = abs(float(entry) - float(zone.sl_price))
            width = cfg["price_area_r"] * planned
            other = None
            if cfg["price_area_mode"] == "max" and broker_stop and abs(float(entry) - float(broker_stop)) > 0:
                # existing orders carry only their broker stop; scale it back to their planned stop with this order's ratio
                ratio = planned / abs(float(entry) - float(broker_stop))
                other = lambda item: cfg["price_area_r"] * abs(item.price - item.sl) * ratio if item.sl else 0.0
            conflict = exposure_rules.price_area_conflict(symbol, side, float(entry), width, exposures, own, other)
            if conflict is not None:
                self._log("lebprime_price_area_blocked", {**base, "reason": "PRICE_AREA_TAKEN", "area_width": round(width, 6),
                          "existing_kind": conflict.kind, "existing_ticket": conflict.ticket, "existing_price": conflict.price}, level="WARNING")
                return "PRICE_AREA_TAKEN"
        new_risk = exposure_rules.stop_risk(side, float(entry), float(broker_stop), float(volume), exposure_rules.value_per_price(symbol_spec))
        balance = float(getattr(account, "balance", 0.0) or 0.0)
        if cfg["enabled"]:
            counted = exposure_rules.open_scope(exposures) if cfg["scope"] == "open" else exposures
            allowed, after, cap = exposure_rules.cap_allows(counted, new_risk, balance, cfg["max_total_risk_pct"])
            if not allowed:
                self._log("lebprime_risk_cap_blocked", {**base, "reason": "RISK_CAP", "new_risk": round(new_risk, 2), "total_after": round(after, 2),
                          "cap": round(cap, 2), "balance": balance, "max_total_risk_pct": cfg["max_total_risk_pct"],
                          "open_positions": sum(1 for item in exposures if item.kind == "POSITION"), "pending_orders": sum(1 for item in exposures if item.kind == "PENDING"),
                          "scope": cfg["scope"]}, level="WARNING")
                return "RISK_CAP"
        if cfg["max_pending_risk_pct"] > 0:
            # Checked last: making room cancels resting orders, which must not happen for an order another rule refuses.
            pending = [item for item in exposures if item.kind == "PENDING" and item.comment not in own]
            mids = self._exposure_mids([context.logical_symbol])
            mid = mids.get(symbol)
            new_distance = abs(float(entry) - mid) / abs(float(entry) - float(broker_stop)) if mid is not None and abs(float(entry) - float(broker_stop)) > 0 else 0.0
            distance = lambda item: exposure_rules.distance_r(item, mids.get(item.symbol))
            if cfg["pending_make_room"]:
                if pending and any(item.symbol not in mids for item in pending):
                    mids.update(self._exposure_mids(self._selected_symbols()))
                give_way = exposure_rules.pending_make_room(pending, new_risk, new_distance, balance, cfg["max_pending_risk_pct"], distance)
            else:
                allowed, _, _ = exposure_rules.cap_allows(pending, new_risk, balance, cfg["max_pending_risk_pct"])
                give_way = [] if allowed else None
            if give_way is None:
                allowed, after, cap = exposure_rules.cap_allows(pending, new_risk, balance, cfg["max_pending_risk_pct"])
                self._log("lebprime_pending_risk_blocked", {**base, "reason": "PENDING_RISK_CAP", "new_risk": round(new_risk, 2), "pending_after": round(after, 2),
                          "cap": round(cap, 2), "balance": balance, "max_pending_risk_pct": cfg["max_pending_risk_pct"], "distance_r": round(new_distance, 3)}, level="WARNING")
                return "PENDING_RISK_CAP"
            if give_way:
                self._log("lebprime_pending_make_room", {**base, "new_risk": round(new_risk, 2), "distance_r": round(new_distance, 3),
                          "cancel_tickets": [item.ticket for item in give_way], "cancel_distance_r": [round(distance(item), 3) for item in give_way]}, level="WARNING")
                if self._cancel_exposures(give_way, {item.ticket: "PENDING_RISK_CAP" for item in give_way}) < len(give_way):
                    return "PENDING_RISK_CAP"  # a cancel failed: do not stack the new order on top
        return None

    def _exposure_mids(self, symbols: Iterable[str]) -> dict[str, float]:
        """Broker symbol -> current mid price, for the given logical symbols (symbols without a tick are left out)."""
        mids: dict[str, float] = {}
        for logical_symbol in symbols:
            try:
                connector = self._connector(logical_symbol)
                tick = self._live_tick(connector)
                if tick is None:
                    continue
                bid = float(self._item_value(tick, "bid", 0.0) or 0.0)
                ask = float(self._item_value(tick, "ask", 0.0) or 0.0)
                if bid > 0 and ask > 0:
                    symbol = str(connector.get_symbol_spec().get("symbol") or getattr(connector, "symbol", logical_symbol))
                    mids[symbol] = (bid + ask) / 2.0
            except Exception:
                continue
        return mids

    def _cancel_exposures(self, items: Iterable[exposure_rules.Exposure], reasons: dict[str, str]) -> int:
        """Cancel the bot's pending orders behind ``items`` with each ticket's reason (restorable). Returns the count cancelled."""
        by_ticket: dict[str, dict[str, Any]] = {}
        for logical_symbol in self._selected_symbols():
            for entry in self.repository.broker_entries_for_symbol(logical_symbol, ("PENDING", "PLACING")):
                if entry.get("mt5_order_ticket"):
                    by_ticket[str(entry["mt5_order_ticket"])] = entry
        cancelled = 0
        for item in items:
            entry = by_ticket.get(item.ticket)
            owner = self.contexts.get(str((entry or {}).get("context_key")))
            if entry is None or owner is None:
                self._log("lebprime_risk_cap_cancel_skipped", {"ticket": item.ticket, "symbol": item.symbol, "reason": "NO_BOT_RECORD"}, level="WARNING")
                continue
            result = self._cancel_broker_entry(owner, SimpleZone(str(entry["zone_id"])), entry, reasons[item.ticket])
            cancelled += int(bool(result.get("ok")))
        return cancelled

    def _enforce_risk_cap(self, now: datetime) -> int:
        """Scope "open": cancel every pending order that would take open-position risk past the cap if it filled now.
        Scope "open_and_pending": when open + pending risk is above the cap, cancel pending orders furthest from
        price first until it is back under.
        Open positions are never touched. Cancelled zones are re-placed by the restore loop once there is room.
        Runs at most every RISK_CAP_CHECK_SECONDS (each check reads the broker book of every symbol)."""
        cfg = self._risk_cap_config()
        if not cfg["enabled"] and cfg["max_orders_per_side"] <= 0 and cfg["max_pending_risk_pct"] <= 0:
            return 0
        last = self.__dict__.get("_risk_cap_checked_at")
        if last is not None and (now - last).total_seconds() < RISK_CAP_CHECK_SECONDS:
            return 0
        self.__dict__["_risk_cap_checked_at"] = now
        symbols = self._selected_symbols()
        if not symbols:
            return 0
        try:
            exposures = self._account_exposures()
            account = self._connector(symbols[0]).get_account_info()
            balance = float(getattr(account, "balance", 0.0) or 0.0)
            mids: dict[str, float] = {}
            for logical_symbol in symbols:
                connector = self._connector(logical_symbol)
                tick = self._live_tick(connector)   # one closed or quiet symbol must not cancel the whole check
                if tick is not None:
                    symbol = str(connector.get_symbol_spec().get("symbol") or getattr(connector, "symbol", logical_symbol))
                    mids[symbol] = (float(self._item_value(tick, "bid", 0.0) or 0.0) + float(self._item_value(tick, "ask", 0.0) or 0.0)) / 2.0
        except Exception as exc:
            self._log("lebprime_risk_cap_check_failed", {"error": str(exc)}, level="ERROR")
            return 0
        if balance <= 0:
            return 0
        distance = lambda item: abs(item.price - mids.get(item.symbol, item.price))
        reasons: dict[str, str] = {}
        if cfg["enabled"]:
            if cfg["scope"] == "open":
                capped = exposure_rules.pending_over_open_cap(exposures, balance, cfg["max_total_risk_pct"])
            else:
                capped = exposure_rules.cap_cancellations(exposures, balance, cfg["max_total_risk_pct"], distance)
            reasons.update({item.ticket: "RISK_CAP" for item in capped})
        left = [item for item in exposures if item.ticket not in reasons or item.kind != "PENDING"]
        for item in exposure_rules.side_count_excess(left, cfg["max_orders_per_side"], distance):
            reasons.setdefault(item.ticket, "SIDE_LIMIT")
        left = [item for item in exposures if item.ticket not in reasons or item.kind != "PENDING"]
        # Across symbols, "furthest" is measured in each order's own stop-widths, not raw price (gold vs US30 points).
        distance_r = lambda item: exposure_rules.distance_r(item, mids.get(item.symbol))
        for item in exposure_rules.pending_risk_excess(left, balance, cfg["max_pending_risk_pct"], distance_r):
            reasons.setdefault(item.ticket, "PENDING_RISK_CAP")
        chosen = [item for item in exposures if item.kind == "PENDING" and item.ticket in reasons]
        if not chosen:
            return 0
        self._log("lebprime_risk_cap_exceeded", {"scope": cfg["scope"], "open_risk": round(exposure_rules.total_risk(exposure_rules.open_scope(exposures)), 2), "total_risk": round(exposure_rules.total_risk(exposures), 2), "cap": round(exposure_rules.cap_amount(balance, cfg["max_total_risk_pct"]), 2),
                  "balance": balance, "cancel_tickets": [item.ticket for item in chosen], "reasons": {item.ticket: reasons[item.ticket] for item in chosen}}, level="WARNING")
        return self._cancel_exposures(chosen, reasons)

    def _pending_resize_config(self) -> dict[str, Any]:
        configured = self._strategy_config().get("pending_resize", {})
        merged = {**PENDING_RESIZE_DEFAULTS, **(configured if isinstance(configured, dict) else {})}
        return {"enabled": bool(merged["enabled"]), "tolerance_pct": max(0.0, float(merged["tolerance_pct"])),
                "min_distance_r": max(0.0, float(merged["min_distance_r"])), "allow_grow": bool(merged["allow_grow"])}

    def _resize_pending_to_balance(self, now: datetime) -> int:
        """Cancel every bot pending order whose lot is more than tolerance_pct above the lot the CURRENT balance gives
        (same sizing as placement), so the restore loop re-places it with the right lot in the same scan.

        * Only shrinks by default. ``pending_resize.allow_grow`` true also replaces an order whose lot is more than
          tolerance_pct BELOW the lot the current balance gives.
        * An order whose entry is within min_distance_r x its stop distance of the price is left for this round:
          cancelling and re-placing it right at the price could miss the fill.
        * When even the broker minimum lot is too much risk for the balance (the placement rule), the order is
          cancelled and the restore loop's sizing check keeps it off the broker until the balance allows it.
        * A fill that races the cancel is reported by the cancel (not confirmed) and the position is managed as usual."""
        cfg = self._pending_resize_config()
        if not cfg["enabled"] or self.risk_manager is None:
            return 0
        last = self.__dict__.get("_pending_resize_checked_at")
        if last is not None and (now - last).total_seconds() < PENDING_RESIZE_CHECK_SECONDS:
            return 0
        self.__dict__["_pending_resize_checked_at"] = now
        symbols = self._selected_symbols()
        if not symbols:
            return 0
        try:
            account = self._connector(symbols[0]).get_account_info()
            exposures = {item.ticket: item for item in self._account_exposures() if item.kind == "PENDING"}
        except Exception as exc:
            self._log("lebprime_pending_resize_failed", {"error": str(exc)}, level="ERROR")
            return 0
        if not exposures or float(getattr(account, "balance", 0.0) or 0.0) <= 0:
            return 0
        gate = self.risk_manager.evaluate_risk_gate(self.risk_state, account, _utc_now(), "LEBPRIME_24H", live_requested=True)
        if not bool(gate.get("live_allowed")):
            return 0
        reduced_risk = bool(gate.get("reduced_risk"))
        cancelled = 0
        for logical_symbol in symbols:
            entries = [entry for entry in self.repository.broker_entries_for_symbol(logical_symbol, ("PENDING",)) if str(entry.get("mt5_order_ticket") or "") in exposures]
            if not entries:
                continue
            connector = self._connector(logical_symbol)
            try:
                spec = connector.get_symbol_spec()
                tick = self._live_tick(connector)
            except Exception as exc:
                self._log("lebprime_pending_resize_failed", {"symbol": logical_symbol, "error": str(exc)}, level="ERROR")
                continue
            mid = None
            if tick is not None:
                mid = (float(self._item_value(tick, "bid", 0.0) or 0.0) + float(self._item_value(tick, "ask", 0.0) or 0.0)) / 2.0 or None
            for entry in entries:
                ticket = str(entry["mt5_order_ticket"])
                order = exposures[ticket]
                context = self.contexts.get(str(entry.get("context_key")))
                zone = None if context is None else next((item for item in context.engine.zones() if item.engine_zone_id == entry.get("zone_id")), None)
                if context is None or zone is None or zone.sl_price is None:
                    continue
                stop_distance = abs(order.price - float(zone.sl_price))
                if mid is not None and stop_distance > 0 and abs(mid - order.price) < cfg["min_distance_r"] * stop_distance:
                    continue
                sizing, _, _ = self._size_entry(context, zone, int(entry.get("entry_number") or 1), order.price, spec, account, reduced_risk)
                target = float(sizing.get("volume") or 0.0) if sizing.get("valid") else 0.0
                tolerance = cfg["tolerance_pct"] / 100.0
                grow = cfg["allow_grow"] and target > 0 and order.volume < target * (1.0 - tolerance) - 1e-9
                if target > 0 and order.volume <= target * (1.0 + tolerance) + 1e-9 and not grow:
                    continue
                self._log("lebprime_pending_resize", {"context": context.key, "zone_id": zone.engine_zone_id, "ticket": ticket,
                                                       "volume": order.volume, "target_volume": target, "balance": float(getattr(account, "balance", 0.0) or 0.0),
                                                       "reason": "LOT_BELOW_BALANCE" if grow else "LOT_ABOVE_BALANCE" if target > 0 else str(sizing.get("reason_code") or sizing.get("reason"))}, level="WARNING")
                result = self._cancel_broker_entry(context, SimpleZone(zone.engine_zone_id), entry, "RISK_RESIZE")
                cancelled += int(bool(result.get("ok")))
        return cancelled

    def _manage_orphaned_broker_entries(self, now: datetime) -> None:
        """Protect broker orders/positions whose zone the engine no longer manages.

        After a restart the engine rebuilds zones from history and can lose (or re-create under another id)
        a zone that still has a live broker order. Without this, a fill of that order is never trailed and
        is only closed by its original 1R stop. Rules:
          * pending order of an orphaned zone -> kept while it has its stop and is younger than the zone
            window (it is then protected once it fills), otherwise cancelled; pending order of a zone the
            engine ended -> cancelled;
          * open position of an orphaned zone, or of a zone the engine has not activated / already closed ->
            the Trail exit is applied from the broker side (stop only tightens; a stop already through the
            price closes the position at market)."""
        owned = self._engine_owned_zones()
        for logical_symbol in self._selected_symbols():
            # CANCELLED / CLOSED too: the broker is the truth, a stale row must not hide a live order or position.
            entries = self.repository.broker_entries_for_symbol(logical_symbol, ("PLACING", "PENDING", "ORDER_HISTORY", "FILLED", "CANCELLED", "CLOSED"))
            entries = [entry for entry in entries if entry.get("mt5_order_ticket") and str(entry.get("context_key")) in owned]
            if not entries:
                continue
            connector = self._connector(logical_symbol)
            try:
                positions = connector.get_bot_positions() if hasattr(connector, "get_bot_positions") else []
                open_orders = connector.get_pending_orders() if hasattr(connector, "get_pending_orders") else []
            except Exception as exc:
                self._log("lebprime_orphan_check_failed", {"symbol": logical_symbol, "error": str(exc)}, level="ERROR")
                continue
            for entry in entries:
                try:
                    self._manage_orphan_entry(connector, entry, owned[str(entry["context_key"])], positions, open_orders, now)
                except Exception as exc:
                    self._log("lebprime_orphan_check_failed", {"zone_id": entry.get("zone_id"), "error": str(exc)}, level="ERROR")

    def _orphan_pending_cancel_reason(self, context: LiveContext, entry: dict[str, Any], pending: Any, now: datetime) -> str | None:
        """Why a pending order of a zone the engine no longer holds must go, or None to keep it.

        Kept while it still carries its stop and is younger than the zone window (the age at which the engine
        expires an untouched zone); otherwise cancelled."""
        if not float(self._item_value(pending, "sl", 0.0) or 0.0):
            return "ORPHANED_NO_STOP"
        window = int(context.engine.parameters.get("zone_window_bars", 0) or 0)
        if window <= 0:
            return None
        row = self.repository.zone(str(entry["zone_id"])) or {}
        created = row.get("created_at") or entry.get("broker_created_at")
        if not created:
            return "ORPHANED_UNKNOWN_AGE"
        age = pd.Timestamp(now) - pd.Timestamp(created)
        if age >= pd.Timedelta(minutes=window * self._timeframe_minutes(context.timeframe)):
            return "ORPHANED_EXPIRED"
        return None

    def _manage_orphan_entry(self, connector: Any, entry: dict[str, Any], zones: dict[str, ZoneRecord], positions: list[Any], open_orders: list[Any], now: datetime) -> None:
        context = self.contexts[str(entry["context_key"])]
        zone_id = str(entry["zone_id"])
        ticket = str(entry.get("mt5_order_ticket") or "")
        comment = str(entry.get("comment") or "")
        zone = zones.get(zone_id)
        position = next(
            (
                item for item in positions
                if ticket in {str(self._item_value(item, "ticket", "") or ""), str(self._item_value(item, "identifier", "") or "")}
                or (comment and str(self._item_value(item, "comment", "") or "") == comment)
            ),
            None,
        )
        if position is None:
            if zone is not None and zone.terminal_state is None:
                return  # the engine still owns this pending order
            pending = next((item for item in open_orders if str(self._item_value(item, "ticket", "") or "") == ticket), None)
            if pending is None:
                return
            if zone is not None:
                # The engine ended this zone (expired, cancelled, exited): its order must not fill.
                reason = f"ZONE_{zone.terminal_state}"
            else:
                reason = self._orphan_pending_cancel_reason(context, entry, pending, now)
                if reason is None:
                    # Still a valid order with its stop at the broker: keep it. If it fills, the position is
                    # adopted below and trailed like any other trade.
                    if entry.get("failure_reason") != "ORPHAN_PENDING_KEPT":
                        entry.update({"failure_reason": "ORPHAN_PENDING_KEPT", "updated_at": now.isoformat()})
                        self.repository.upsert_broker_entry(entry)
                        self._log("lebprime_orphan_order_kept", {"context": context.key, "zone_id": zone_id, "ticket": ticket}, level="WARNING")
                    return
            self._log("lebprime_orphan_order_found", {"context": context.key, "zone_id": zone_id, "ticket": ticket, "reason": reason}, level="ERROR")
            self._cancel_broker_entry(context, SimpleZone(zone_id), entry, reason)
            return
        if zone is not None and zone.terminal_state is None and zone.activated_bar_index is not None:
            return  # the engine is trailing this trade itself
        reason = "ORPHANED_ZONE" if zone is None else (f"ZONE_{zone.terminal_state}" if zone.terminal_state else "ENGINE_NOT_ACTIVATED")
        position_ticket = str(self._item_value(position, "ticket", "") or "")
        side = "BUY" if int(self._item_value(position, "type", 0) or 0) == 0 else "SELL"
        direction = 1.0 if side == "BUY" else -1.0
        fill = float(self._item_value(position, "price_open", 0.0) or entry.get("normalized_price") or entry.get("entry_price") or 0.0)
        original_sl = self._strategy_stop(entry, fill)
        current_sl = float(self._item_value(position, "sl", 0.0) or 0.0)
        raw_time = self._item_value(position, "time_msc") or self._item_value(position, "time")
        offset = int(getattr(connector, "server_time_offset_seconds", 0) or 0)
        if raw_time:
            seconds = float(raw_time) / (1000.0 if float(raw_time) > 10_000_000_000 else 1.0)
            fill_time = pd.Timestamp(seconds - offset, unit="s", tz="UTC")
        else:
            fill_time = pd.Timestamp(entry.get("broker_filled_at") or now)
        if not original_sl or not fill:
            return
        if reason == "ENGINE_NOT_ACTIVATED":
            # The engine activates on the close of the fill candle; give it two candles before stepping in.
            grace = pd.Timedelta(minutes=2 * self._timeframe_minutes(context.timeframe))
            if pd.Timestamp(now) - fill_time < grace:
                return
        level, info = self._orphan_trail_stop(context, side, fill, original_sl, fill_time)
        state = {"context": context.key, "zone_id": zone_id, "ticket": position_ticket, "reason": reason, "side": side,
                 "fill": fill, "original_sl": original_sl, "broker_sl": current_sl, "fill_time": fill_time.isoformat(), **info}
        if entry.get("failure_reason") != f"ORPHAN_MANAGED:{reason}":
            entry.update({"failure_reason": f"ORPHAN_MANAGED:{reason}", "updated_at": now.isoformat()})
            self.repository.upsert_broker_entry(entry)
            self._log("lebprime_orphan_position_adopted", state, level="ERROR")
        if level is None:
            return
        action = self._apply_protective_stop(connector, position, side, level, comment="LP340-ORPHAN-TRAIL")
        if action["action"] == "move_stop_skipped" and action.get("reason") == "BROKER_STOP_ALREADY_TIGHTER":
            self._pending_stops.pop(position_ticket, None)
            return  # the broker stop is already at least this tight
        self._track_pending_stop(context, zone_id, position, side, level, "LP340-ORPHAN-TRAIL", action)
        level = float(action.get("sl", level))
        ok = bool(action.get("ok", False))
        if action["action"] == "close_at_market":
            self._log("lebprime_orphan_position_closed", {**state, "stop": level, "price": action.get("price"), "ok": ok, "result": action.get("result")}, level="ERROR" if not ok else "INFO")
            self._record_event(context, zone_id, "TRAIL_EXIT", now.isoformat(), price=action.get("price"), broker_order_id=ticket,
                               metadata={"orphan": True, "reason": reason, "stop": level, "ok": ok})
            return
        if action["action"] not in {"move_stop", "move_stop_clamped"}:
            self._log("lebprime_orphan_stop_deferred", {**state, **action}, level="WARNING")
            return
        self._log("lebprime_orphan_stop_moved", {**state, "stop": level, "ok": ok, "result": action.get("result")}, level="INFO" if ok else "ERROR")
        self._record_event(context, zone_id, "STOP_MOVED", now.isoformat(), price=level, broker_order_id=ticket,
                           metadata={"orphan": True, "reason": reason, "ok": ok, "clamped": action["action"] == "move_stop_clamped",
                                     **{k: v for k, v in info.items() if k != "risk"}})

    # ------------------------------------------------------------------ protective stops against live prices
    @staticmethod
    def _round_to_tick(price: float, tick_size: float, digits: int, mode: str = "nearest") -> float:
        if tick_size <= 0:
            return price
        steps = price / tick_size
        steps = math.floor(steps + 1e-9) if mode == "down" else math.ceil(steps - 1e-9) if mode == "up" else round(steps)
        return round(steps * tick_size, digits)

    def _apply_protective_stop(self, connector: Any, position: Any, side: str, stop: float, *, comment: str) -> dict[str, Any]:
        """Send a tighter stop for an open position, checked against the live bid/ask first.

        * price already through the stop (bid <= stop for a BUY, ask >= stop for a SELL) -> close at market,
          because the engine's stop has traded and the broker would reject the SL anyway;
        * stop closer to price than the broker minimum (stops/freeze level, plus one tick) -> the closest
          stop the broker accepts is sent instead, and the action is marked not done so it is retried;
        * stop not tighter than the broker SL -> nothing is sent (a stop is never loosened).
        The returned action has ``done`` = the broker now holds the engine's stop (or the position is closed)."""
        ticket = str(self._item_value(position, "ticket", "") or "")
        direction = 1.0 if side == "BUY" else -1.0
        try:
            spec = connector.get_symbol_spec() if hasattr(connector, "get_symbol_spec") else {}
        except Exception:
            spec = {}
        spec = spec or {}
        point = float(spec.get("point") or 0.0)
        tick_size = float(spec.get("trade_tick_size") or point or 0.0)
        digits = int(spec.get("digits", 5)) if spec else 5
        stop = self._round_to_tick(float(stop), tick_size, digits)
        current_sl = float(self._item_value(position, "sl", 0.0) or 0.0)
        base: dict[str, Any] = {"ticket": ticket, "sl": stop, "desired_sl": stop, "broker_sl": current_sl}
        if current_sl and (stop - current_sl) * direction <= 1e-12:
            return {**base, "action": "move_stop_skipped", "reason": "BROKER_STOP_ALREADY_TIGHTER", "ok": True, "done": True}
        price = 0.0
        try:
            tick = connector.get_tick() if hasattr(connector, "get_tick") else None
            price = float(getattr(tick, "bid" if side == "BUY" else "ask", 0.0) or 0.0) if tick is not None else 0.0
        except Exception:
            price = 0.0
        if price > 0 and (price - stop) * direction <= 0:
            try:
                ok, result = connector.close_position(ticket, comment=comment)
                return {**base, "action": "close_at_market", "price": price, "reason": "PRICE_THROUGH_STOP", "ok": bool(ok), "result": str(result), "done": bool(ok)}
            except Exception as exc:
                return {**base, "action": "close_at_market", "price": price, "reason": "PRICE_THROUGH_STOP", "ok": False, "error": str(exc), "done": False}
        send = stop
        clamped = False
        if price > 0:
            min_distance = max(int(spec.get("stops_level", 0) or 0), int(spec.get("freeze_level", 0) or 0)) * point + tick_size
            limit = self._round_to_tick(price - direction * min_distance, tick_size, digits, "down" if side == "BUY" else "up")
            if (stop - limit) * direction > 1e-12:
                send, clamped = limit, True
                if current_sl and (send - current_sl) * direction <= 1e-12:
                    return {**base, "sl": send, "action": "move_stop_deferred", "price": price, "reason": "STOP_TOO_CLOSE_TO_PRICE", "ok": True, "done": False}
        action = {**base, "sl": send, "action": "move_stop_clamped" if clamped else "move_stop", "price": price or None}
        if clamped:
            action["reason"] = "STOP_TOO_CLOSE_TO_PRICE"
        elif price <= 0:
            action["reason"] = "NO_LIVE_TICK"
        try:
            ok, result = connector.modify_position_sltp(ticket, sl=send, tp=None, comment=comment)
            action.update({"ok": bool(ok), "result": str(result), "done": bool(ok) and not clamped})
        except Exception as exc:
            action.update({"ok": False, "error": str(exc), "done": False})
        return action

    def _track_pending_stop(self, context: LiveContext, zone_id: str, position: Any, side: str, stop: float, comment: str, action: dict[str, Any]) -> None:
        ticket = str(self._item_value(position, "ticket", "") or "")
        if not ticket:
            return
        if action.get("done"):
            self._pending_stops.pop(ticket, None)
            return
        previous = self._pending_stops.get(ticket, {})
        failures = 0 if action.get("ok", False) else int(previous.get("failures", 0)) + 1
        delay = STOP_MANAGER_INTERVAL_SECONDS if not failures else min(STOP_MANAGER_MAX_BACKOFF_SECONDS, STOP_MANAGER_INTERVAL_SECONDS * 2 ** failures)
        self._pending_stops[ticket] = {
            "logical_symbol": context.logical_symbol, "context_key": context.key, "zone_id": zone_id, "side": side,
            "stop": float(action.get("desired_sl", stop)), "comment": comment, "failures": failures,
            "next_try": time.monotonic() + delay,
        }
        self._log("lebprime_stop_pending", {"context": context.key, "zone_id": zone_id, **action}, level="WARNING")

    def _run_stop_manager_safely(self) -> None:
        try:
            self.manage_stops()
        except Exception as exc:
            self._log("lebprime_stop_manager_failed", {"error": str(exc)}, level="ERROR")

    def manage_stops(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Retry engine stops the broker does not hold yet, against the live bid/ask (every ~1.5 s).

        Only stops that were clamped to the broker minimum distance or failed to send are watched; a stop the
        broker holds is the broker's job. Each retry closes at market if price has traded through the engine
        stop, sends the engine stop if the broker accepts it now, or tightens the clamped stop as price moves
        away. The trail itself is unchanged: it still only moves on candle closes in the engine."""
        lock_actions = self._run_profit_lock_safely(force=force) + self._retry_pending_closes(force=force)
        if not self._pending_stops or not self.started or not self.live_requested:
            return lock_actions
        clock = time.monotonic()
        if not force and clock - self._last_stop_check < STOP_MANAGER_INTERVAL_SECONDS:
            return lock_actions
        self._last_stop_check = clock
        actions: list[dict[str, Any]] = list(lock_actions)
        symbols = sorted({item["logical_symbol"] for item in self._pending_stops.values()})
        for logical_symbol in symbols:
            due = {ticket: item for ticket, item in self._pending_stops.items()
                   if item["logical_symbol"] == logical_symbol and (force or item["next_try"] <= clock)}
            if not due:
                continue
            connector = self._connector(logical_symbol)
            try:
                positions = {str(self._item_value(item, "ticket", "") or ""): item for item in connector.get_bot_positions()}
            except Exception as exc:
                self._log("lebprime_stop_manager_failed", {"symbol": logical_symbol, "error": str(exc)}, level="ERROR")
                continue
            for ticket, item in due.items():
                position = positions.get(ticket)
                if position is None:
                    self._pending_stops.pop(ticket, None)
                    self._log("lebprime_stop_watch_ended", {"context": item["context_key"], "zone_id": item["zone_id"], "ticket": ticket, "reason": "POSITION_CLOSED"})
                    continue
                action = self._apply_protective_stop(connector, position, item["side"], item["stop"], comment=item["comment"])
                action.update({"context": item["context_key"], "zone_id": item["zone_id"], "source": "stop_manager"})
                if action["action"] != "move_stop_deferred":
                    actions.append(action)
                    level = "INFO" if action.get("ok") else "ERROR"
                    self._log("lebprime_stop_manager_action", action, level=level)
                if action.get("done"):
                    self._pending_stops.pop(ticket, None)
                    continue
                failures = 0 if action.get("ok", False) else int(item.get("failures", 0)) + 1
                delay = STOP_MANAGER_INTERVAL_SECONDS if not failures else min(STOP_MANAGER_MAX_BACKOFF_SECONDS, STOP_MANAGER_INTERVAL_SECONDS * 2 ** failures)
                item.update({"failures": failures, "next_try": clock + delay})
        return actions

    def _retry_pending_closes(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Send again a close the engine asked for (SL_HIT, TP2_HIT, EARLY_EXIT ...) and the broker did not confirm.

        The exit event is processed once, so one refused close (requote, lost connection, market closed) left the
        position open until its broker stop. Retried with a growing delay until the position is gone."""
        actions: list[dict[str, Any]] = []
        clock = time.monotonic()
        for ticket, item in list(self._pending_closes.items()):
            if not self.started or not self.live_requested or (not force and item["next_try"] > clock) or self._market_closed_wait(item["logical_symbol"]):
                continue
            action: dict[str, Any] = {"action": "close_position", "ticket": ticket, "context": item["context_key"], "zone_id": item["zone_id"], "source": "close_retry", "ok": False}
            try:
                connector = self._connector(item["logical_symbol"])
                if all(str(self._item_value(position, "ticket", "") or "") != ticket for position in connector.get_bot_positions()):
                    self._pending_closes.pop(ticket, None)
                    continue
                ok, result = connector.close_position(ticket, comment=item["comment"])
                action.update({"ok": bool(ok), "result": str(result)})
                if not ok and self._is_market_closed_result(result):
                    self._note_market_closed(item["logical_symbol"], "close_position", ticket)
            except Exception as exc:
                action["error"] = str(exc)
            actions.append(action)
            self._log("lebprime_close_retry", action, level="WARNING" if action["ok"] else "ERROR")
            if action["ok"]:
                self._pending_closes.pop(ticket, None)
                continue
            item["failures"] += 1
            item["next_try"] = clock + min(STOP_MANAGER_MAX_BACKOFF_SECONDS, STOP_MANAGER_INTERVAL_SECONDS * 2 ** item["failures"])
        return actions

    def _profit_lock_config(self) -> dict[str, Any]:
        configured = self._strategy_config().get("profit_lock", {})
        merged = {**PROFIT_LOCK_DEFAULTS, **(configured if isinstance(configured, dict) else {})}
        return {"enabled": bool(merged["enabled"]), "trigger_r": float(merged["trigger_r"]),
                "keep_fraction": float(merged["keep_fraction"]), "min_step_r": float(merged["min_step_r"]), "floor_r": float(merged.get("floor_r", 0.0) or 0.0)}

    def _run_profit_lock_safely(self, *, force: bool = False) -> list[dict[str, Any]]:
        try:
            return self.manage_profit_lock(force=force)
        except Exception as exc:
            self._log("lebprime_profit_lock_failed", {"error": str(exc)}, level="ERROR")
            return []

    def manage_profit_lock(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Lock keep_fraction of the best profit of every open bot position once it has reached +trigger_r.

        Runs with the stop manager (~every 1.5 s), from the broker side: risk = |broker fill - original zone SL|,
        peak = best bid (BUY) / ask (SELL) seen since the fill. The new stop only ever tightens, goes through
        _apply_protective_stop (price already through it -> close at market; too close -> clamped and retried by
        the stop manager) and is sent only when it improves the broker SL by at least min_step_r."""
        settings = self._profit_lock_config()
        if not settings["enabled"] or not self.started or not self.live_requested:
            return []
        clock = time.monotonic()
        if not force and clock - self._last_lock_check < STOP_MANAGER_INTERVAL_SECONDS:
            return []
        self._last_lock_check = clock
        actions: list[dict[str, Any]] = []
        seen: set[str] = set()
        for logical_symbol in self._selected_symbols():
            entries = self.repository.broker_entries_for_symbol(logical_symbol, ("PLACING", "PENDING", "ORDER_HISTORY", "FILLED"))
            if not entries and not any(item.get("logical_symbol") == logical_symbol for item in self._lock_state.values()):
                continue
            connector = self._connector(logical_symbol)
            try:
                positions = connector.get_bot_positions() if hasattr(connector, "get_bot_positions") else []
            except Exception as exc:
                self._log("lebprime_profit_lock_failed", {"symbol": logical_symbol, "error": str(exc)}, level="ERROR")
                continue
            # Only an open position needs a price. No live quote = market closed: the broker holds the stop.
            tick = self._live_tick(connector) if positions else None
            if positions and tick is None:
                seen.update(str(self._item_value(item, "ticket", "") or "") for item in positions)
                continue
            for position in positions or []:
                ticket = str(self._item_value(position, "ticket", "") or "")
                if not ticket:
                    continue
                seen.add(ticket)
                action = self._profit_lock_position(connector, logical_symbol, position, tick, entries, settings)
                if action is not None:
                    actions.append(action)
            for ticket in [key for key, item in self._lock_state.items() if item.get("logical_symbol") == logical_symbol and key not in seen]:
                self._lock_state.pop(ticket, None)   # position closed
        return actions

    def _strategy_stop(self, entry: dict[str, Any], fill: float) -> float:
        """The stop that defines 1R for this trade. With the candle-close SL the broker row holds the emergency stop at
        2R, so +1R was measured as +0.5R and break-even / trail started at twice the distance."""
        broker_stop = float(entry.get("sl") or 0.0)
        zone_stop = float((self.repository.zone(str(entry.get("zone_id"))) or {}).get("stop_loss") or 0.0)
        same_side = (fill - zone_stop) * (fill - broker_stop) > 0
        if broker_stop and zone_stop and fill and same_side and abs(fill - zone_stop) < 0.98 * abs(fill - broker_stop):
            return zone_stop
        return broker_stop

    def _lock_entry_for(self, position: Any, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        ids = {str(self._item_value(position, name, "") or "") for name in ("ticket", "identifier")} - {""}
        comment = str(self._item_value(position, "comment", "") or "")
        for entry in entries:
            if {str(entry.get("mt5_order_ticket") or ""), str(entry.get("mt5_position_ticket") or "")} & ids:
                return entry
        if comment:
            return next((entry for entry in entries if str(entry.get("comment") or "") == comment), None)
        return None

    def _profit_lock_position(self, connector: Any, logical_symbol: str, position: Any, tick: Any, entries: list[dict[str, Any]], settings: dict[str, Any]) -> dict[str, Any] | None:
        ticket = str(self._item_value(position, "ticket", "") or "")
        state = self._lock_state.get(ticket)
        if state is None:
            entry = self._lock_entry_for(position, entries)
            if entry is None:
                # a stale row (CLOSED / CANCELLED) must not hide a live position: the broker is the truth
                entry = self._lock_entry_for(position, self.repository.broker_entries_for_symbol(logical_symbol, ("CANCELLED", "CLOSED")))
            if entry is None or not float(entry.get("sl") or 0.0):
                # without the original zone stop R cannot be measured (the broker SL may already be trailed)
                self._lock_state[ticket] = {"logical_symbol": logical_symbol, "unmanaged": True}
                self._log("lebprime_profit_lock_skipped", {"symbol": logical_symbol, "ticket": ticket, "reason": "NO_ORIGINAL_STOP"}, level="WARNING")
                return None
            position_type = self._item_value(position, "type", None)
            if position_type is not None:
                side = "BUY" if int(position_type) == 0 else "SELL"
            else:
                side = "BUY" if str(entry.get("side", "")).upper() in {"BUY", "LONG"} else "SELL"
            fill = float(self._item_value(position, "price_open", 0.0) or 0.0) or float(entry.get("normalized_price") or entry.get("entry_price") or 0.0)
            original_sl = self._strategy_stop(entry, fill)
            direction = 1.0 if side == "BUY" else -1.0
            risk = (fill - original_sl) * direction
            if fill <= 0 or original_sl <= 0 or risk <= 0:
                return None   # no usable original stop: nothing to measure R against
            state = {"logical_symbol": logical_symbol, "side": side, "fill": fill, "risk": risk, "peak_r": 0.0,
                     "zone_id": entry.get("zone_id"), "context_key": entry.get("context_key")}
            self._lock_state[ticket] = state
        if state.get("unmanaged"):
            return None
        side, fill, risk = state["side"], state["fill"], state["risk"]
        direction = 1.0 if side == "BUY" else -1.0
        prices = [float(self._item_value(position, "price_current", 0.0) or 0.0)]
        if tick is not None:
            prices.append(float(self._item_value(tick, "bid" if side == "BUY" else "ask", 0.0) or 0.0))
        prices = [price for price in prices if price > 0]
        if prices:
            best = max(prices) if side == "BUY" else min(prices)
            state["peak_r"] = max(state["peak_r"], (best - fill) * direction / risk)
        if state["peak_r"] < settings["trigger_r"]:
            return None
        lock_r = max(settings["keep_fraction"] * state["peak_r"], settings["floor_r"])
        level = fill + direction * lock_r * risk
        current_sl = float(self._item_value(position, "sl", 0.0) or 0.0)
        if current_sl and (level - current_sl) * direction < settings["min_step_r"] * risk:
            return None
        action = self._apply_protective_stop(connector, position, side, level, comment=PROFIT_LOCK_COMMENT)
        action.update({"source": "profit_lock", "zone_id": state.get("zone_id"), "peak_r": round(state["peak_r"], 3), "lock_r": round(lock_r, 3)})
        context = self.contexts.get(str(state.get("context_key") or ""))
        if context is not None and action.get("action") != "move_stop_skipped":
            self._track_pending_stop(context, str(state.get("zone_id") or ""), position, side, level, PROFIT_LOCK_COMMENT, action)
        self._log("lebprime_profit_lock", {"symbol": logical_symbol, **action}, level="INFO" if action.get("ok", True) else "ERROR")
        return action

    @staticmethod
    def _offset(connector: Any) -> int:
        return int(getattr(connector, "server_time_offset_seconds", 0) or 0)

    @staticmethod
    def _broker_time(item: Any, fallback: datetime, offset_seconds: int = 0) -> str:
        """MT5 deal/order times are broker server time written as epoch; return real UTC."""
        raw = LebPrimeLiveService._item_value(item, "time_msc") or LebPrimeLiveService._item_value(item, "time")
        if raw is None:
            return fallback.isoformat()
        try:
            unit = "ms" if float(raw) > 10_000_000_000 else "s"
            return (pd.to_datetime(raw, unit=unit, utc=True) - pd.Timedelta(seconds=int(offset_seconds))).isoformat()
        except Exception:
            return fallback.isoformat()

    # A lot below the minimum is rounded up to it (Christian, 20 Nov 2026), unless that would put
    # more than this share of the balance at risk on one entry.
    MIN_LOT_ROUND_UP_MAX_RISK_PERCENT = 2.0

    def _round_up_to_min_lot(self, context: LiveContext, zone: ZoneRecord, entry_number: int, sizing: dict[str, Any], trade_plan: dict[str, Any], symbol_spec: dict[str, Any], account: Any) -> dict[str, Any]:
        if sizing.get("valid") or str(sizing.get("reason_code") or "") != "volume_below_min":
            return sizing
        min_volume = float(sizing.get("min_volume") or 0.0)
        raw_lot = float(sizing.get("raw_lot") or 0.0)
        if min_volume <= 0 or raw_lot <= 0:
            return sizing
        balance = float(getattr(account, "balance", 0.0) or 0.0)
        risk_money = min_volume * float(trade_plan["sl_distance_pips"]) * float(symbol_spec.get("pip_value_per_lot") or 0.0)
        risk_percent = risk_money / balance * 100.0 if balance > 0 else 999.0
        # lebprime_v3_4_0.min_lot_max_risk_pct (default 2.0): with a 0.5% risk rule this must be lowered, or a
        # tight-stop zone on a small balance can still risk up to 2% at the broker minimum lot.
        try:
            limit = float(self._strategy_config().get("min_lot_max_risk_pct", self.MIN_LOT_ROUND_UP_MAX_RISK_PERCENT))
        except (TypeError, ValueError):
            limit = self.MIN_LOT_ROUND_UP_MAX_RISK_PERCENT
        if risk_percent > limit:
            return {**sizing, "reason_code": "volume_below_min_risk_too_high", "min_lot_risk_percent": risk_percent}
        self._log(
            "lebprime_lot_rounded_up",
            {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry_number, "raw_lot": raw_lot, "volume": min_volume, "risk_money": round(risk_money, 2), "risk_percent": round(risk_percent, 2)},
            level="INFO",
        )
        return {**sizing, "valid": True, "volume": min_volume, "normalized_volume": min_volume, "rounded_up_to_min": True}

    @staticmethod
    def _tp1_close_volume(volume: float, symbol_spec: dict[str, Any]) -> float:
        """Half the position rounded down to the broker step; the whole position when half (or what
        would remain) is below the broker minimum."""
        step = float(symbol_spec.get("volume_step") or 0.01)
        vmin = float(symbol_spec.get("volume_min") or step)
        half = int((volume / 2.0) / step + 1e-9) * step
        half = round(half, 8)
        if half + 1e-12 < vmin or (volume - half) + 1e-12 < vmin:
            return volume
        return half

    def _manage_broker_lifecycle(self, context: LiveContext, zone: ZoneRecord, event_type: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Apply engine lifecycle decisions to the primary family's broker orders."""
        connector = self._connector(context.logical_symbol)
        actions: list[dict[str, Any]] = []
        positions: list[Any] = []
        for label in ("ENTRY1", "ENTRY2"):
            order_id = payload.get(f"{label.lower()}_order_id")
            position = None
            if hasattr(connector, "find_bot_position"):
                position = connector.find_bot_position(order_id, self._order_comment(zone.engine_zone_id, label))
            if position is not None and all(str(getattr(item, "ticket", "")) != str(getattr(position, "ticket", "")) for item in positions):
                positions.append(position)

        if event_type in {"ENTRY1_ACTIVATED", "ENTRY2_ACTIVATED"}:
            actions.append({"action": "candle_touch_observed", "broker_authoritative": True, "proven_positions": [str(getattr(item, "ticket", "")) for item in positions]})
            return actions
        if event_type == "TP1_HIT":
            entry2 = self.repository.broker_entry(zone.engine_zone_id, 2)
            if entry2 and entry2.get("broker_status") in {"PLACING", "PENDING"} and entry2.get("mt5_order_ticket"):
                actions.append(self._cancel_broker_entry(context, zone, entry2, "TP1_HIT"))
            symbol_spec = connector.get_symbol_spec() if positions else {}
            for position in positions:
                volume = float(getattr(position, "volume", 0.0) or 0.0)
                close_volume = self._tp1_close_volume(volume, symbol_spec)
                try:
                    if close_volume + 1e-12 >= volume:
                        ok, result = connector.close_position(getattr(position, "ticket"), comment="LP340-TP1")
                        actions.append({"action": "full_close_at_tp1", "ticket": str(getattr(position, "ticket", "")), "ok": bool(ok), "result": str(result)})
                        continue
                    ok, result = connector.close_partial(getattr(position, "ticket"), close_volume, comment="LP340-TP1")
                    actions.append({"action": "partial_close", "ticket": str(getattr(position, "ticket", "")), "ok": bool(ok), "result": str(result)})
                except Exception as exc:
                    actions.append({"action": "partial_close", "ticket": str(getattr(position, "ticket", "")), "ok": False, "error": str(exc)})
            return actions
        if event_type in {"CANCELED", "EXPIRED"}:
            for entry in self.repository.broker_entries_for_zone(zone.engine_zone_id):
                if entry.get("broker_status") in {"PLACING", "PENDING"} and entry.get("mt5_order_ticket"):
                    actions.append(self._cancel_broker_entry(context, zone, entry, event_type))
            return actions
        if event_type == "STOP_MOVED":
            # Trail exit: move the broker SL of the open Entry 1 position (break-even, then trailing). The new
            # stop is checked against the live bid/ask first (see _apply_protective_stop); a stop the broker
            # cannot take yet stays with the stop manager, which retries it every couple of seconds.
            stop = float(event_price) if (event_price := payload.get("stop_moved_to")) is not None else None
            if stop is None:
                return actions
            side = "BUY" if payload.get("side") == "BUY" else "SELL"
            for position in positions:
                action = self._apply_protective_stop(connector, position, side, stop, comment="LP340-TRAIL")
                self._track_pending_stop(context, zone.engine_zone_id, position, side, stop, "LP340-TRAIL", action)
                actions.append(action)
            return actions
        if event_type in TRADE_EXIT_EVENTS:
            for position in positions:
                try:
                    ok, result = connector.close_position(getattr(position, "ticket"), comment=f"LP340-{event_type}")
                    actions.append({"action": "close_position", "ticket": str(getattr(position, "ticket", "")), "ok": bool(ok), "result": str(result)})
                except Exception as exc:
                    actions.append({"action": "close_position", "ticket": str(getattr(position, "ticket", "")), "ok": False, "error": str(exc)})
                if not actions[-1]["ok"]:
                    self._pending_closes[str(getattr(position, "ticket", ""))] = {
                        "logical_symbol": context.logical_symbol, "context_key": context.key, "zone_id": zone.engine_zone_id,
                        "comment": f"LP340-{event_type}", "failures": 1, "next_try": time.monotonic() + STOP_MANAGER_INTERVAL_SECONDS}
        return actions

    def _cancel_broker_entry(self, context: LiveContext, zone: ZoneRecord, entry: dict[str, Any], reason: str) -> dict[str, Any]:
        connector = self._connector(context.logical_symbol)
        ticket = str(entry.get("mt5_order_ticket") or "")
        skipped = {"action": "cancel_pending", "order_id": ticket, "entry_number": entry["entry_number"], "ok": False, "skipped": "MARKET_CLOSED"}
        if self._market_closed_wait(context.logical_symbol):
            return skipped   # 15,887 refused cancels on 25-27 Dec; an order cannot fill while the market is closed
        try:
            ok, result = connector.cancel_pending_order(ticket)
            if not ok and self._is_market_closed_result(result):
                self._note_market_closed(context.logical_symbol, "cancel_pending", ticket)
                return {**skipped, "result": str(result)}
            if ok:
                self._note_market_open(context.logical_symbol)
            confirmed = bool(ok)
            if confirmed and hasattr(connector, "get_pending_orders"):
                confirmed = not any(str(self._item_value(item, "ticket", "") or "") == ticket for item in connector.get_pending_orders())
            if confirmed:
                # Window cancellations keep their reason so the zone can be re-placed when the window ends.
                entry.update({"broker_status": "CANCELLED", "broker_closed_at": _utc_now().isoformat(), "failure_reason": f"{WINDOW_CANCEL_PREFIX}{reason}" if reason in RESTORABLE_REASONS else None, "updated_at": _utc_now().isoformat()})
                self.repository.upsert_broker_entry(entry)
                self._log("lebprime_pending_order_cancelled", {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry["entry_number"], "ticket": ticket, "reason": reason})
            else:
                entry.update({"failure_reason": f"CANCEL_NOT_CONFIRMED:{reason}", "updated_at": _utc_now().isoformat()})
                self.repository.upsert_broker_entry(entry)
                self._log("lebprime_pending_order_skipped", {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry["entry_number"], "ticket": ticket, "reason": "CANCEL_NOT_CONFIRMED"}, level="ERROR")
            return {"action": "cancel_pending", "order_id": ticket, "entry_number": entry["entry_number"], "ok": confirmed, "result": str(result)}
        except Exception as exc:
            entry.update({"failure_reason": f"CANCEL_FAILED:{exc}", "updated_at": _utc_now().isoformat()})
            self.repository.upsert_broker_entry(entry)
            self._log("lebprime_pending_order_skipped", {"context": context.key, "zone_id": zone.engine_zone_id, "entry_number": entry["entry_number"], "ticket": ticket, "reason": f"CANCEL_FAILED:{exc}"}, level="ERROR")
            return {"action": "cancel_pending", "order_id": ticket, "entry_number": entry["entry_number"], "ok": False, "error": str(exc)}

    def _record_event(
        self,
        context: LiveContext,
        zone_id: str,
        event_type: str,
        event_time: str,
        *,
        price: float | None = None,
        family_id: str | None = None,
        broker_order_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.repository.append_event(
            {
                "logical_symbol": context.logical_symbol,
                "mt5_symbol": context.mt5_symbol,
                "timeframe": context.timeframe,
                "zone_id": zone_id,
                "family_id": family_id,
                "event_type": event_type,
                "event_time": event_time,
                "price": price,
                "broker_order_id": broker_order_id,
                "metadata": metadata or {},
            }
        )

    def _persist_context_safely(self, context: LiveContext, now: datetime) -> None:
        try:
            self._persist_context(context, now)
        except Exception as exc:   # full disk: a status row must not end the scan and leave open trades unmanaged
            self._log("lebprime_context_persist_failed", {"context": context.key, "error": str(exc)}, level="ERROR")

    def _persist_context(self, context: LiveContext, now: datetime) -> None:
        alert = self._candle_alert(context, now)
        metrics = context.engine.metrics()
        self.repository.upsert_context(
            {
                "context_key": context.key,
                "logical_symbol": context.logical_symbol,
                "mt5_symbol": context.mt5_symbol,
                "timeframe": context.timeframe,
                "status": "ERROR" if alert else context.status,
                "last_closed_candle": context.last_closed_candle,
                "last_scan_time": context.last_scan_time,
                "candidate_count": len(context.engine._candidate_diagnostics),
                "live_zones": sum(1 for zone in context.engine.zones() if not zone.terminal_state),
                "pending_limits": metrics.get("pending_limits", 0),
                "active_trades": metrics.get("active_trades", 0),
                "historical_active_trades": context.historical_active_trades,
                "realtime_activations": context.realtime_activations,
                "last_error": alert or context.last_error or context.last_execution_error,
                "heartbeat": context.heartbeat,
                "updated_at": now.isoformat(),
            }
        )

    def status_snapshot(self) -> dict[str, Any]:
        snapshot = self.repository.status_snapshot()
        persisted = {row["context_key"]: row for row in snapshot["contexts"]}
        contexts = []
        for context in self.contexts.values():
            row = persisted.get(context.key, {})
            contexts.append(
                {
                    "context_key": context.key,
                    "logical_symbol": context.logical_symbol,
                    "mt5_symbol": context.mt5_symbol,
                    "timeframe": context.timeframe,
                    "status": context.status if context.status != "IDLE" else row.get("status", "IDLE"),
                    "last_closed_candle": context.last_closed_candle or row.get("last_closed_candle"),
                    "last_scan_time": context.last_scan_time or row.get("last_scan_time"),
                    "candidate_count": len(context.engine._candidate_diagnostics) or row.get("candidate_count", 0),
                    "live_zones": sum(1 for zone in context.engine.zones() if not zone.terminal_state) or row.get("live_zones", 0),
                    "pending_limits": context.engine.metrics().get("pending_limits", 0) or row.get("pending_limits", 0),
                    "active_trades": context.engine.metrics().get("active_trades", 0) or row.get("active_trades", 0),
                    "historical_active_trades": context.historical_active_trades or row.get("historical_active_trades", 0),
                    "realtime_activations": context.realtime_activations or row.get("realtime_activations", 0),
                    "last_error": context.last_error or context.last_execution_error or row.get("last_error"),
                    "heartbeat": context.heartbeat or row.get("heartbeat"),
                }
            )
        runtime_state = snapshot.get("runtime_state", {}) or {}
        heartbeat = pd.to_datetime(runtime_state.get("heartbeat"), utc=True, errors="coerce")
        stale_seconds = int(self.config.get("dashboard", {}).get("stale_heartbeat_seconds", 120) or 120)
        runtime_fresh = bool(not pd.isna(heartbeat) and (_utc_now() - heartbeat.to_pydatetime()).total_seconds() <= stale_seconds)
        operational = bool(self.started or (runtime_state.get("started") and runtime_fresh))
        return {
            "strategy": STRATEGY_NAME,
            "enabled": self.enabled,
            "execution_mode": "LIVE" if self.live_requested else "DRY",
            "started": operational,
            "startup_block_reason": self.startup_block_reason or runtime_state.get("startup_block_reason"),
            "service_heartbeat": runtime_state.get("heartbeat"),
            "service_pid": runtime_state.get("pid"),
            "contexts": contexts,
            "context_count": len(contexts),
            "last_scan_seconds": self.last_scan_seconds,
            "last_scan_bars": self.last_scan_bars,
            "pending_stops": len(self._pending_stops),
            "symbols": self._selected_symbols(),
            "timeframes": self._selected_timeframes(),
            **{key: value for key, value in snapshot.items() if key != "contexts"},
        }

    def shutdown(self) -> None:
        for connector in self.connectors.values():
            if hasattr(connector, "shutdown"):
                connector.shutdown()
        self.started = False
        self._persist_runtime_state(False, None)
