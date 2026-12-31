"""Strict check of settings changed from the dashboard or Telegram.

Used only when settings are saved, previewed or imported.  The bot itself never calls it to
decide anything: a file that is already on disk keeps working, and problems in it are only logged.
A value that was already in the file and is not being changed is never a reason to refuse a save.
"""

from __future__ import annotations

import math
from typing import Any

# path: (lowest, highest, whole number)
RANGES: dict[str, tuple[float, float, bool]] = {
    "risk.risk_percent": (0.01, 5, False),
    "risk.min_balance": (0, 10_000_000, False),
    "risk.min_lot": (0.001, 100, False),
    "risk.max_lot": (0.001, 100, False),
    "risk.live_max_lot": (0.001, 100, False),
    "risk.min_practical_volume": (0, 100, False),
    "risk.max_daily_drawdown_pct": (0, 100, False),
    "risk.max_daily_loss_percent": (0, 100, False),
    "risk.max_session_drawdown_pct": (0, 100, False),
    "risk.max_weekly_loss_percent": (0, 100, False),
    "risk.max_trades_per_day": (0, 100_000, True),
    "risk.max_trades_per_symbol": (0, 100_000, True),
    "risk.max_consecutive_losses": (0, 1_000, True),
    "risk.pause_after_losses_hours": (0, 720, False),
    "risk.min_margin_level": (0, 100_000, False),
    "dashboard.refresh_seconds": (1, 3_600, False),
    "dashboard.stale_heartbeat_seconds": (5, 86_400, False),
    "lebprime_v3_4_0.bars_to_fetch": (120, 50_000, True),
    "lebprime_v3_4_0.max_spread_points": (0, 1_000_000, False),
    "lebprime_v3_4_0.risk_limits.daily_loss_pct": (0, 100, False),
    "lebprime_v3_4_0.risk_limits.weekly_loss_pct": (0, 100, False),
    "lebprime_v3_4_0.risk_limits.max_consecutive_losses": (0, 1_000, True),
    "lebprime_v3_4_0.risk_limits.loss_streak_pause_minutes": (0, 10_080, False),
    "lebprime_v3_4_0.risk_limits.max_trades_per_day": (0, 100_000, True),
}
OBJECTS = ("lebprime_v3_4_0", "lebprime_v3_4_0.risk_limits", "lebprime_v3_4_0.parameters", "lebprime_v3_4_0.max_spread_points_by_symbol")
STORAGE_PATHS = ("storage.database_path", "storage.state_path", "storage.history_cache_path")
TRADING_MODES = {"DRY_RUN", "LIVE", "VALIDATION_TEST", "DEMO", "BACKTEST", "PAPER", "PAPER_TRADING", "TEST", "VALIDATION", "SIM", "SIMULATION", "BT", "REPLAY"}
# A number in these sections may not be emptied; elsewhere an empty value means "no limit set".
NUMBER_REQUIRED = ("risk.", "dashboard.", "storage.", "mt5.", "bot.", "cooldowns.", "safety.", "lebprime_v3_4_0.bars_to_fetch", "lebprime_v3_4_0.risk_limits.")
# Optional settings the code reads that are not in the defaults.
KNOWN_TOP = {
    "ai", "analytics", "collection", "correlation_monitoring", "decision_logging", "economic_calendar", "family_profiles",
    "historical_data", "lebprime_v3_4_0", "market_data", "market_schedule", "mode", "persistence", "position_sizing",
    "resolved_runtime", "time_machine",
}
KNOWN_RISK = {
    "cooldown_after_loss_minutes", "cooldown_after_trade_minutes", "family_risk_multipliers", "high_vol_atr_ratio_threshold",
    "high_vol_risk_multiplier", "live_max_lot", "live_risk_multiplier", "max_consecutive_losses", "max_daily_drawdown_pct",
    "max_daily_loss_percent", "max_session_drawdown_pct", "max_weekly_loss_percent", "min_practical_volume",
    "pause_after_losses_hours", "quality_buckets", "reduced_risk_multiplier_after_drawdown", "reduced_risk_trigger_drawdown_pct",
    "risk_by_symbol", "risk_by_symbol_timeframe", "risk_by_timeframe", "short_risk_multiplier", "weekend_protection",
}
MISSING = object()


def get_path(config: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(config, dict) or part not in config:
            return MISSING
        config = config[part]
    return config


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _shown(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 40 else text[:37] + "..."


def settings_problems(config: dict[str, Any], previous: dict[str, Any] | None = None, defaults: dict[str, Any] | None = None) -> list[str]:
    """Problems in ``config``; values equal to the ones in ``previous`` are skipped.

    ``defaults`` is the runtime config: it tells which sections exist and which type a value has.
    """
    problems: dict[str, str] = {}
    before = previous if isinstance(previous, dict) else {}
    reference = defaults if isinstance(defaults, dict) else {}

    def walk(value: Any, old: Any, ref: Any, path: str) -> None:
        if old is not MISSING and repr(value) == repr(old):
            return
        known = ref if ref not in (MISSING, None) else old
        if isinstance(value, float) and not math.isfinite(value):
            problems[path] = f"{path} must be a normal number"
        elif isinstance(known, dict) or path in OBJECTS:
            if not isinstance(value, dict):
                problems[path] = f"{path} must be a group of settings, not {_shown(value)}"
        elif isinstance(known, list):
            if not isinstance(value, list):
                problems[path] = f"{path} must be a list, not {_shown(value)}"
        elif isinstance(known, bool):
            if not isinstance(value, bool):
                problems[path] = f"{path} must be on or off, not {_shown(value)}"
        elif _is_number(known) or path in RANGES:
            empty = value is None or value == ""
            if (empty and path.startswith(NUMBER_REQUIRED)) or (not empty and not _is_number(value)):
                problems[path] = f"{path} must be a number, not {_shown(value)}"
        if isinstance(value, dict):
            for key, item in value.items():
                child = f"{path}.{key}" if path else str(key)
                old_item = old.get(key, MISSING) if isinstance(old, dict) else MISSING
                ref_item = ref.get(key, MISSING) if isinstance(ref, dict) else MISSING
                if old_item is MISSING and ref_item is MISSING and reference:
                    if (path == "" and key not in KNOWN_TOP) or (path == "risk" and key not in KNOWN_RISK):
                        problems[child] = f"{child} is not a setting of this bot"
                        continue
                walk(item, old_item, ref_item, child)
        elif isinstance(value, list):
            old_items = old if isinstance(old, list) else []
            for index, item in enumerate(value):
                walk(item, old_items[index] if index < len(old_items) else MISSING, MISSING, f"{path}[{index}]")

    walk(config, before if previous is not None else MISSING, reference or MISSING, "")

    def changed(path: str) -> Any:
        value = get_path(config, path)
        return MISSING if value is MISSING or path in problems or repr(value) == repr(get_path(before, path)) else value

    for path, (low, high, whole) in RANGES.items():
        value = changed(path)
        if _is_number(value) and not (low <= value <= high and (not whole or value == int(value))):
            problems[path] = f"{path} must be {'a whole number ' if whole else ''}between {low:g} and {high:,} (got {_shown(value)})"
    for path in STORAGE_PATHS:
        value = changed(path)
        if value is MISSING:
            continue
        text = value if isinstance(value, str) else ""
        if not text.strip() or text.startswith(("/", "~")) or "\\" in text or ":" in text or "\x00" in text or ".." in text.split("/"):
            problems[path] = f"{path} must be a file inside the bot folder (got {_shown(value)})"
    mode = changed("bot.trading_mode")
    if mode is not MISSING and str(mode).strip().upper() not in TRADING_MODES:
        problems["bot.trading_mode"] = f"bot.trading_mode {_shown(mode)} is not a trading mode"
    return list(problems.values())
