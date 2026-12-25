"""LebPrime Pine-derived candle engine."""

from __future__ import annotations

from services.indicator_lab.engine import IndicatorEngine
from services.indicator_lab.features import EVENT_MOMENTS, FeatureTracker, flatten_snapshot
from services.indicator_lab.models import Candle, ZoneRecord

LEBPRIME_INDICATOR_VERSION = "3.4.0"
MIN_DEPARTURE_PERCENT = 0.15
TP1_R = 1.0
TP2_R = 2.0
SL_SWING_PIVOT_LEN = 2
MAX_AFTER_ZONE_SWING_BARS = 60
EXECUTION_LIVE = "Live broker"
EXECUTION_PINE = "Pine indicator"
STOP_CLOSE = "Candle close (Pine)"
STOP_TOUCH = "Price touch"
LEG_SIZING_OWN = "Own stop distance"
LEG_SIZING_EQUAL = "Entry 1 distance (equal lots)"
LEG_RISK_WEIGHT = 0.5  # Entry 1 and Entry 2 each carry half of the configured risk, as in the live runtime.
FOREX_CURRENCIES = {
    "EUR", "USD", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF", "SEK", "NOK", "DKK",
    "SGD", "HKD", "ZAR", "MXN", "TRY", "PLN", "CNH", "HUF", "CZK",
}


def is_forex_symbol(ticker: str) -> bool:
    """Approximate Pine's syminfo.type == "forex" from a broker ticker such as EURUSD or EURUSD.m."""
    letters = "".join(ch for ch in str(ticker or "").upper() if ch.isalpha())
    return len(letters) >= 6 and letters[:3] in FOREX_CURRENCIES and letters[3:6] in FOREX_CURRENCIES


TRADER_ENTRIES = {"Close confirmation", "Sweep reclaim", "Rejection candle", "Break of structure"}

# VSS3 pieces (Live model, all off by default; see the "VSS3 pieces" parameters).
VSS3_TYPE_B = "VSS3_TYPE_B"
VSS3_FLIP = "VSS3_FLIP"
VSS3_TYPE_A = "VSS3_TYPE_A"
# VSS3 type A (the replica's default zone, vss3match nsim._run with the "A" settings): 4 momentum candles in a
# row (body >= 0.5 x 20-candle average body), zone = the candle 5 back, clamped to 1 x ATR(20) around its middle,
# overlapping same-side zones merged, LIMIT once the zone is 10 candles old and a candle prints 0.15 % beyond it.
VSS3_TYPE_A_SPAN = 4
VSS3_TYPE_A_MULT = 0.5
VSS3_TYPE_A_BOFF = 5
VSS3_TYPE_A_MAX_ATR = 1.0
VSS3_TYPE_A_MIN_AGE_BARS = 10
VSS3_TYPE_A_SPACING = 5
VSS3_TYPE_A_CAP = 30
VSS3_EXTRA_STATE = "VSS3_EXTRA"  # pine_state of extra zones: never on the LebPrime chart (no overlap / capacity slot)
VSS3_TYPE_B_RUN = 4  # four same-direction candles; the zone is the first of them
VSS3_FLIP_WATCH_MAX_BARS = 300000


class LebPrimeEngine(IndicatorEngine):
    """Candle-by-candle implementation of LebPrime Boundary 9 zone lifecycle."""

    indicator = "LEBPRIME"

    def __init__(self, parameters: dict | None = None, *, symbol: str = "XAUUSD", timeframe: str = "M1") -> None:
        super().__init__(parameters, symbol=symbol, timeframe=timeframe)
        self._features = FeatureTracker()
        self._pending: list[dict] = []
        self._candidate_diagnostics: list[dict] = []
        self._candidate_diagnostics_by_id: dict[str, dict] = {}
        self._last_demand_candidate: int | None = None
        self._last_supply_candidate: int | None = None
        self._bull_leg = False
        self._bear_leg = False
        self._prev_bull_qual = False
        self._prev_bear_qual = False
        self._sequence = 0
        self._last_day = ""
        self._swing_highs: list[tuple[int, str, float]] = []
        self._swing_lows: list[tuple[int, str, float]] = []
        # Zones that still need work each candle (live on the chart or holding a trade). Same order as
        # self._zones; kept short so long backtests do not rescan every zone ever created.
        self._open_zones: list[ZoneRecord] = []
        self._pool_source: list[ZoneRecord] | None = None
        self._pool_len = 0
        self._scan_from_index: int | None = None
        # VSS3 flips: zones whose trade was stopped at its first stop, waiting for a candle to close beyond them.
        self._vss3_flip_watch: list[dict] = []

    def _zone_id(self, demand: bool, bar: Candle) -> str:
        day = bar.timestamp[5:10].replace("-", "")
        side = "B" if demand else "S"
        tf = self.timeframe.replace("M", "") + "M" if self.timeframe.startswith("M") else self.timeframe
        prefix = "XAU" if "XAU" in self.symbol or "GOLD" in self.symbol else self.symbol
        return f"{prefix}-{tf}-{side}-{day}-LEB{self._sequence + 1:02d}"

    def _bar_at_offset(self, offset: int) -> Candle:
        return self._bars[-1 - int(offset)]

    def _is_momentum(self, bar: Candle, avg_body: float, demand: bool) -> bool:
        return (bar.close > bar.open if demand else bar.close < bar.open) and abs(bar.close - bar.open) >= avg_body * float(self.parameters["body_mult"])

    def _is_compression_offset(self, offset: int, avg_body: float, atr: float) -> bool:
        bar = self._bar_at_offset(offset)
        return abs(bar.close - bar.open) <= avg_body * float(self.parameters["compression_body_mult"]) or (bar.high - bar.low) <= atr * float(self.parameters["compact_range_atr"])

    def _compact_diagnostics(self, avg_body: float, atr: float) -> dict:
        start = int(self.parameters["momentum_count"])
        end = int(self.parameters["momentum_count"]) + int(self.parameters["compact_search_bars"]) - 1
        immediate_end = min(end, int(self.parameters["momentum_count"]) + int(self.parameters["immediate_base_bars"]) - 1)
        compact_end = start
        compact_count = 0
        still_inside_base = True
        candles = []
        body_threshold = avg_body * float(self.parameters["compression_body_mult"])
        range_threshold = atr * float(self.parameters["compact_range_atr"])
        for offset in range(start, end + 1):
            bar = self._bar_at_offset(offset)
            body = abs(bar.close - bar.open)
            rng = bar.high - bar.low
            compressed = body <= body_threshold or rng <= range_threshold
            if still_inside_base:
                if compressed:
                    compact_end = offset
                    compact_count += 1
                else:
                    still_inside_base = False
            candles.append(
                {
                    "offset": offset,
                    "bar_index": bar.index,
                    "timestamp": bar.timestamp,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "body": body,
                    "range": rng,
                    "body_threshold": body_threshold,
                    "range_threshold": range_threshold,
                    "is_compression": compressed,
                    "included": offset <= compact_end and compact_count >= int(self.parameters["compact_base_min_bars"]),
                }
            )
        fallback = compact_count < int(self.parameters["compact_base_min_bars"])
        selected_end = immediate_end if fallback else compact_end
        return {
            "start_offset": start,
            "end_offset": selected_end,
            "raw_compact_end_offset": compact_end,
            "immediate_end_offset": immediate_end,
            "compact_count": compact_count,
            "mode": "FALLBACK_IMMEDIATE" if fallback else "COMPACT",
            "candles": candles,
        }

    def _compact_end(self, avg_body: float, atr: float) -> int:
        return int(self._compact_diagnostics(avg_body, atr)["end_offset"])

    def _range_high(self, start: int, end: int) -> float:
        return max(self._bar_at_offset(offset).high for offset in range(start, end + 1))

    def _range_low(self, start: int, end: int) -> float:
        return min(self._bar_at_offset(offset).low for offset in range(start, end + 1))

    def _last_opposing(self, demand: bool, start: int, end: int) -> int:
        best = start
        for offset in range(start, end + 1):
            bar = self._bar_at_offset(offset)
            if bar.close < bar.open if demand else bar.close > bar.open:
                best = offset
                break
        return best

    def _smallest_range(self, start: int, end: int) -> int:
        best = start
        best_range = self._bar_at_offset(start).high - self._bar_at_offset(start).low
        for offset in range(start, end + 1):
            bar = self._bar_at_offset(offset)
            rng = bar.high - bar.low
            if rng < best_range:
                best = offset
                best_range = rng
        return best

    def _bounds(self, demand: bool, avg_body: float, atr: float) -> tuple[float, float, int, int, dict]:
        compact = self._compact_diagnostics(avg_body, atr)
        start = int(compact["start_offset"])
        end = int(compact["end_offset"])
        method = str(self.parameters["zone_refinement"])
        if not bool(self.parameters["use_refinement"]) or method == "Full Base (Boundary 9)":
            return self._range_high(start, end), self._range_low(start, end), end, end, compact
        if method == "Last Opposing Candle":
            off = self._last_opposing(demand, start, end)
            bar = self._bar_at_offset(off)
            return bar.high, bar.low, end, off, compact
        if method == "Extreme Wick + Tight Body":
            off = self._smallest_range(start, end)
            bar = self._bar_at_offset(off)
            if demand:
                return max(bar.open, bar.close), self._range_low(start, end), end, off, compact
            return self._range_high(start, end), min(bar.open, bar.close), end, off, compact
        off = self._smallest_range(start, end)
        bar = self._bar_at_offset(off)
        return bar.high, bar.low, end, off, compact

    def _valid_width(self, width: float, atr: float) -> bool:
        return width >= atr * float(self.parameters["min_zone_width_atr"])

    def _max_width_allowed(self, atr: float) -> float:
        return atr * float(self.parameters["max_zone_width_atr"])

    def _min_width_required(self, atr: float) -> float:
        return atr * float(self.parameters["min_zone_width_atr"])

    def _clamp_zone_bounds(self, top: float, bottom: float, atr: float) -> tuple[float, float]:
        max_width = atr * float(self.parameters["max_zone_width_atr"])
        width = top - bottom
        if width > max_width:
            excess = width - max_width
            top -= excess / 2.0
            bottom += excess / 2.0
        return top, bottom

    def _tv_parity(self) -> bool:
        """Live model with TradingView zone parity: the zone itself follows the Pine lifecycle."""
        return self._live_mode() and bool(self.parameters.get("tv_zone_parity", False))

    def _pine_zone_rules(self) -> bool:
        """Zone creation follows Pine exactly (Pine model, or Live model with TradingView parity)."""
        return not self._live_mode() or bool(self.parameters.get("tv_zone_parity", False))

    def _zone_on_chart(self, zone: ZoneRecord) -> bool:
        """Is this zone still live on the TradingView chart (blocks overlaps, uses a capacity slot)?"""
        if zone.metadata.get("vss3_extra"):
            return False  # VSS3 type B / flip zones are extra orders, never part of the LebPrime chart
        if self._tv_parity():
            return zone.metadata.get("pine_state") is None
        return zone.terminal_state is None

    def _zone_needs_work(self, zone: ZoneRecord) -> bool:
        return zone.terminal_state is None or (self._tv_parity() and zone.metadata.get("pine_state") is None)

    def _sync_open_zones(self) -> list[ZoneRecord]:
        # Rebuild if the zone list was replaced or grown from outside (tests, restored state).
        if self._pool_source is not self._zones or self._pool_len != len(self._zones):
            self._open_zones = [zone for zone in self._zones if self._zone_needs_work(zone)]
            self._pool_source = self._zones
            self._pool_len = len(self._zones)
        return self._open_zones

    def _live_side_count(self, demand: bool) -> int:
        self._sync_open_zones()
        side = "DEMAND" if demand else "SUPPLY"
        return sum(1 for zone in self._open_zones if zone.side == side and self._zone_on_chart(zone))

    def _has_overlap(self, demand: bool, top: float, bottom: float) -> bool:
        if bool(self.parameters["allow_overlap"]):
            return False
        tol = float(self.parameters["overlap_tolerance"])
        side = "DEMAND" if demand else "SUPPLY"
        for zone in self._sync_open_zones():
            if zone.side == side and self._zone_on_chart(zone):
                if top >= zone.zone_bottom - tol and bottom <= zone.zone_top + tol:
                    return True
        return False

    def _buffer(self) -> float:
        ticker = self.symbol.upper()
        for idx in range(1, 7):
            custom_symbol = str(self.parameters.get(f"custom_symbol{idx}", "") or "").upper()
            if custom_symbol and (ticker == custom_symbol or custom_symbol in ticker):
                return float(self.parameters.get(f"custom_buffer{idx}", 0.0) or 0.0)
        if "XAU" in ticker or "GOLD" in ticker:
            return float(self.parameters["gold_buffer"])
        if "XAG" in ticker or "SILVER" in ticker:
            return float(self.parameters["silver_buffer"])
        if "US30" in ticker or "DJI" in ticker:
            return float(self.parameters["us30_buffer"])
        if "NAS" in ticker or "USTEC" in ticker or "US100" in ticker:
            return float(self.parameters["nas_buffer"])
        if "WTI" in ticker or "USOIL" in ticker:
            return float(self.parameters["wti_buffer"])
        if is_forex_symbol(ticker):
            return float(self.parameters["forex_jpy_buffer"] if "JPY" in ticker else self.parameters["forex_buffer"])
        return float(self.parameters["fallback_buffer"])

    def _vss3_buffer(self) -> float:
        """VSS3 stop buffer beyond the zone's far edge (gold $2, US30 / NAS 20 points; silver, WTI and EURUSD
        scaled from gold's $2 by their typical ATR). Other symbols use the normal LebPrime buffer."""
        ticker = self.symbol.upper()
        if "XAU" in ticker or "GOLD" in ticker:
            return float(self.parameters.get("vss3_gold_buffer", 2.0))
        if "XAG" in ticker or "SILVER" in ticker:
            return float(self.parameters.get("vss3_silver_buffer", 0.048))
        if "US30" in ticker or "DJI" in ticker:
            return float(self.parameters.get("vss3_us30_buffer", 20.0))
        if "NAS" in ticker or "USTEC" in ticker or "US100" in ticker:
            return float(self.parameters.get("vss3_nas_buffer", 20.0))
        if "WTI" in ticker or "USOIL" in ticker:
            return float(self.parameters.get("vss3_wti_buffer", 0.14))
        if is_forex_symbol(ticker) and "JPY" not in ticker:
            return float(self.parameters.get("vss3_forex_buffer", 0.00045))
        return self._buffer()

    def _vss3_far_edge_sl(self) -> bool:
        return self._live_mode() and bool(self.parameters.get("vss3_far_edge_sl", False))

    def _first_swing_low_after_zone(self, source_bar_index: int, fallback: float) -> tuple[float, int | None, str | None]:
        for bar_index, timestamp, value in self._swing_lows:
            if bar_index > source_bar_index and bar_index - source_bar_index <= MAX_AFTER_ZONE_SWING_BARS:
                return value, bar_index, timestamp
        return fallback, None, None

    def _first_swing_high_after_zone(self, source_bar_index: int, fallback: float) -> tuple[float, int | None, str | None]:
        for bar_index, timestamp, value in self._swing_highs:
            if bar_index > source_bar_index and bar_index - source_bar_index <= MAX_AFTER_ZONE_SWING_BARS:
                return value, bar_index, timestamp
        return fallback, None, None

    def _structural_stop(self, demand: bool, top: float, bottom: float, source_bar_index: int) -> tuple[float, dict]:
        if self._vss3_far_edge_sl():
            # VSS3: stop just beyond the zone's far edge plus the VSS3 buffer (no swing search).
            buffer = self._vss3_buffer()
            stop = bottom - buffer if demand else top + buffer
            return stop, {"structural_swing_price": None, "structural_swing_bar_index": None, "structural_swing_time": None, "structural_swing_kind": "VSS3_FAR_EDGE"}
        buffer = self._buffer()
        base = getattr(self, "_ctx_base", (None, None))
        if self._live_mode() and str(self.parameters.get("sl_mode", "Structural swing")) == "Full base extreme" and base[0] is not None:
            # Stop beyond the whole base (its true high/low), never inside the zone.
            stop = min(float(base[1]), bottom) - buffer if demand else max(float(base[0]), top) + buffer
            return stop, {"structural_swing_price": None, "structural_swing_bar_index": None, "structural_swing_time": None, "structural_swing_kind": "FULL_BASE"}
        if self._live_mode() and str(self.parameters.get("sl_mode", "Structural swing")) == "Zone far edge":
            # Tighter stop: just beyond the zone's far edge (plus the symbol buffer), ignoring older swings.
            stop = bottom - buffer if demand else top + buffer
            return stop, {"structural_swing_price": None, "structural_swing_bar_index": None, "structural_swing_time": None, "structural_swing_kind": "ZONE_EDGE"}
        return self._pine_structural_stop(demand, top, bottom, source_bar_index)

    def _pine_structural_stop(self, demand: bool, top: float, bottom: float, source_bar_index: int) -> tuple[float, dict]:
        """Pine ``f_structuralStop``: first swing after the zone (within 60 bars) or the far edge, plus the buffer."""
        buffer = self._buffer()
        if demand:
            swing, swing_bar, swing_time = self._first_swing_low_after_zone(source_bar_index, bottom)
            stop = min(swing, bottom) - buffer
            kind = "LOW"
        else:
            swing, swing_bar, swing_time = self._first_swing_high_after_zone(source_bar_index, top)
            stop = max(swing, top) + buffer
            kind = "HIGH"
        return stop, {"structural_swing_price": swing, "structural_swing_bar_index": swing_bar, "structural_swing_time": swing_time, "structural_swing_kind": kind}

    def _entry_stop_target(self, demand: bool, top: float, bottom: float, source_bar_index: int) -> tuple[float, float, float, float, dict]:
        entry = top if demand else bottom
        stop, swing = self._structural_stop(demand, top, bottom, source_bar_index)
        risk = abs(entry - stop)
        tp1_r, tp2_r = self._tp_multiples()
        tp1 = entry + risk * tp1_r if demand else entry - risk * tp1_r
        tp2 = entry + risk * tp2_r if demand else entry - risk * tp2_r
        return entry, stop, tp1, tp2, swing

    def _vss3_order_bounds(self, top: float, bottom: float, context: dict | None) -> tuple[float, float]:
        """VSS3 width clamp: the zone used for the order is no wider than x ATR(20) of the candidate candle,
        shrunk equally from both sides. The chart zone (lifecycle, overlap) keeps its own bounds."""
        mult = float(self.parameters.get("vss3_width_clamp_atr", 0.0) or 0.0)
        atr = (context or {}).get("vss3_atr20")
        if not self._live_mode() or mult <= 0.0 or not atr:
            return top, bottom
        max_width = mult * float(atr)
        width = top - bottom
        if width > max_width:
            excess = width - max_width
            return top - excess / 2.0, bottom + excess / 2.0
        return top, bottom

    def _order_levels(self, demand: bool, top: float, bottom: float, source_bar_index: int, context: dict | None) -> tuple[float, float, float, float, dict, float, float]:
        """Entry, stop, TP1, TP2, swing info and the order zone (top, bottom) of a LebPrime zone.

        Without the VSS3 clamp this is exactly ``_entry_stop_target``. With it, the entry sits at the clamped near
        edge; the stop comes from the clamped zone only when the VSS3 far-edge stop is on (as in the VSS3 study)."""
        otop, obot = self._vss3_order_bounds(top, bottom, context)
        if (otop, obot) == (top, bottom):
            entry, stop, tp1, tp2, swing = self._entry_stop_target(demand, top, bottom, source_bar_index)
            return entry, stop, tp1, tp2, swing, top, bottom
        stop_top, stop_bottom = (otop, obot) if self._vss3_far_edge_sl() else (top, bottom)
        stop, swing = self._structural_stop(demand, stop_top, stop_bottom, source_bar_index)
        entry = otop if demand else obot
        risk = abs(entry - stop)
        tp1_r, tp2_r = self._tp_multiples()
        tp1 = entry + risk * tp1_r if demand else entry - risk * tp1_r
        tp2 = entry + risk * tp2_r if demand else entry - risk * tp2_r
        return entry, stop, tp1, tp2, swing, otop, obot

    @staticmethod
    def _body_breaks_zone(bar: Candle, demand: bool, top: float, bottom: float) -> bool:
        return min(bar.open, bar.close) < bottom if demand else max(bar.open, bar.close) > top

    def _post_limit_invalidated(self, bar: Candle, demand: bool, top: float, bottom: float) -> bool:
        """Pine ``invalidAfterCreated``: after LIMIT CREATED, Close mode cancels on the close, not the body."""
        if self.parameters["invalidation"] == "Wick":
            return bar.low < bottom if demand else bar.high > top
        return bar.close < bottom if demand else bar.close > top

    def _pre_limit_invalidated(self, bar: Candle, demand: bool, top: float, bottom: float) -> bool:
        wick_break = bar.low < bottom if demand else bar.high > top
        return wick_break if self.parameters["invalidation"] == "Wick" else self._body_breaks_zone(bar, demand, top, bottom)

    @staticmethod
    def _stop_confirmed(bar: Candle, demand: bool, stop_level: float) -> bool:
        body_top = max(bar.open, bar.close)
        body_bottom = min(bar.open, bar.close)
        body_size = body_top - body_bottom
        if body_size <= 0.0:
            return False
        if demand:
            body_beyond = max(0.0, min(body_top, stop_level) - body_bottom)
            return bar.close < stop_level and body_beyond >= body_size * 0.5
        body_beyond = max(0.0, body_top - max(body_bottom, stop_level))
        return bar.close > stop_level and body_beyond >= body_size * 0.5

    @staticmethod
    def _departure_ready(bar: Candle, demand: bool, top: float, bottom: float) -> bool:
        reference = top if demand else bottom
        distance_percent = abs(bar.close - reference) / abs(bar.close) * 100.0 if bar.close else 0.0
        outside = bar.low > top and bar.close > top if demand else bar.high < bottom and bar.close < bottom
        return outside and distance_percent >= MIN_DEPARTURE_PERCENT

    @staticmethod
    def _departure_diagnostics(bar: Candle, demand: bool, top: float, bottom: float) -> dict:
        reference = top if demand else bottom
        departure_percent = abs(bar.close - reference) / abs(bar.close) * 100.0 if bar.close else 0.0
        completely_outside = bar.low > top and bar.close > top if demand else bar.high < bottom and bar.close < bottom
        return {
            "reference_edge": reference,
            "departure_percent": departure_percent,
            "completely_outside": completely_outside,
            "departure_ready": completely_outside and departure_percent >= MIN_DEPARTURE_PERCENT,
        }

    def _new_candidate_diagnostic(
        self,
        demand: bool,
        raw_top: float,
        raw_bottom: float,
        top: float,
        bottom: float,
        source_index: int,
        target_offset: int,
        compact: dict,
        zone_id: str,
        bar: Candle,
        atr: float,
        context: dict,
        *,
        same_side_spacing_ok: bool,
        initial_overlap_ok: bool,
        width_ok: bool,
    ) -> dict:
        source = self._bars[source_index]
        target = self._bar_at_offset(target_offset)
        delay = int(self.parameters["zone_confirm_delay"])
        due_bar = bar.index + delay
        due_time = bar.timestamp if delay == 0 else None
        item = {
            "candidate_id": zone_id,
            "side": "BUY" if demand else "SELL",
            "candidate_bar_index": bar.index,
            "candidate_time": bar.timestamp,
            "source_bar_index": source.index,
            "source_time": source.timestamp,
            "raw_zone_top": raw_top,
            "raw_zone_bottom": raw_bottom,
            "clamped_zone_top": top,
            "clamped_zone_bottom": bottom,
            "zone_width": top - bottom,
            "ATR": atr,
            "min_width_required": self._min_width_required(atr),
            "max_width_allowed": self._max_width_allowed(atr),
            "compact_base_start": context.get("base_start_bar_index"),
            "compact_base_end": context.get("base_end_bar_index"),
            "compact_base_start_offset": int(compact["start_offset"]),
            "compact_base_end_offset": int(compact["end_offset"]),
            "refinement_method": str(self.parameters["zone_refinement"]),
            "refined_bar_index": target.index,
            "refined_bar_time": target.timestamp,
            "same_side_spacing_ok": same_side_spacing_ok,
            "initial_overlap_ok": initial_overlap_ok,
            "confirmation_due_bar": due_bar,
            "confirmation_due_time": due_time,
            "width_ok": width_ok,
            "pending_bars_json": [],
            "outcome": None,
            "outcome_reason": None,
            "limit_created_bar_index": None,
            "limit_created_time": None,
            "zone_created": False,
            "limit_created": False,
        }
        self._candidate_diagnostics.append(item)
        self._candidate_diagnostics_by_id[zone_id] = item
        return item

    def _candidate_pending_row(self, pending: dict, bar: Candle) -> dict:
        demand = bool(pending["demand"])
        top = float(pending["top"])
        bottom = float(pending["bottom"])
        source = self._bars[int(pending["source_index"])]
        body_invalidated = self._body_breaks_zone(bar, demand, top, bottom)
        wick_invalidated = bar.low < bottom if demand else bar.high > top
        departure = self._departure_diagnostics(bar, demand, top, bottom)
        old_enough = bar.index - source.index >= int(self.parameters["min_bars_after_source"])
        return {
            "current_bar_time": bar.timestamp,
            "current_bar_index": bar.index,
            "source_age_bars": bar.index - source.index,
            "body_invalidated": body_invalidated,
            "wick_invalidated": wick_invalidated,
            "final_pre_limit_invalidated": self._pre_limit_invalidated(bar, demand, top, bottom),
            "reference_edge": departure["reference_edge"],
            "close": bar.close,
            "high": bar.high,
            "low": bar.low,
            "departure_percent": departure["departure_percent"],
            "completely_outside": departure["completely_outside"],
            "departure_ready": departure["departure_ready"],
            "old_enough": old_enough,
            "confirmation_complete": bar.index >= int(pending["due"]),
            "overlap_at_creation": not bool((pending.get("diagnostic") or {}).get("initial_overlap_ok", True)),
            "live_capacity_available": self._live_side_count(demand) < int(self.parameters["max_zones"]),
        }

    @staticmethod
    def _set_candidate_outcome(diagnostic: dict | None, outcome: str, reason: str | None = None, **updates: object) -> None:
        if not diagnostic or diagnostic.get("outcome"):
            return
        diagnostic["outcome"] = outcome
        diagnostic["outcome_reason"] = reason or outcome
        diagnostic.update(updates)

    def _limit_creation_ready(self, bar: Candle, demand: bool, top: float, bottom: float, source_index: int) -> bool:
        source = self._bars[source_index]
        ready = bar.index - source.index >= int(self.parameters["min_bars_after_source"]) and self._departure_ready(bar, demand, top, bottom)
        min_dep = float(self.parameters.get("min_departure_atr", 0.0) or 0.0)
        if ready and min_dep > 0.0 and self._live_mode():
            atr = self._atr(int(self.parameters["atr_len"]))
            gap = (bar.close - top) if demand else (bottom - bar.close)
            ready = bool(atr) and gap >= min_dep * float(atr)
        return ready

    def _update_swings(self) -> None:
        if len(self._bars) < SL_SWING_PIVOT_LEN * 2 + 1:
            return
        pivot_pos = len(self._bars) - 1 - SL_SWING_PIVOT_LEN
        pivot = self._bars[pivot_pos]
        left = self._bars[pivot_pos - SL_SWING_PIVOT_LEN:pivot_pos]
        right = self._bars[pivot_pos + 1:pivot_pos + 1 + SL_SWING_PIVOT_LEN]
        if all(pivot.high > item.high for item in left + right):
            self._swing_highs.append((pivot.index, pivot.timestamp, pivot.high))
            self._swing_highs = self._swing_highs[-300:]
        if all(pivot.low < item.low for item in left + right):
            self._swing_lows.append((pivot.index, pivot.timestamp, pivot.low))
            self._swing_lows = self._swing_lows[-300:]

    def _momentum_candles(self, demand: bool, avg_body: float) -> list[dict]:
        body_threshold = avg_body * float(self.parameters["body_mult"])
        candles = []
        for offset in range(int(self.parameters["momentum_count"]) - 1, -1, -1):
            item = self._bar_at_offset(offset)
            body = abs(item.close - item.open)
            candles.append(
                {
                    "offset": offset,
                    "bar_index": item.index,
                    "timestamp": item.timestamp,
                    "open": item.open,
                    "high": item.high,
                    "low": item.low,
                    "close": item.close,
                    "body": body,
                    "body_threshold": body_threshold,
                    "qualifies": self._is_momentum(item, avg_body, demand),
                }
            )
        return candles

    def _zone_context(self, demand: bool, candidate: Candle, source_offset: int, target_offset: int, compact: dict, avg_body: float, atr: float, bull_count: int, bear_count: int, overlap_detected: bool) -> dict:
        source = self._bar_at_offset(source_offset)
        target = self._bar_at_offset(target_offset)
        start_bar = self._bar_at_offset(int(compact["start_offset"]))
        end_bar = self._bar_at_offset(int(compact["end_offset"]))
        candidate_body = abs(candidate.close - candidate.open)
        body_threshold = avg_body * float(self.parameters["body_mult"])
        base_bars = abs(int(compact["end_offset"]) - int(compact["start_offset"])) + 1
        compact_body_ratio = None
        compact_range_ratio = None
        compact_candles = [item for item in compact["candles"] if int(item["offset"]) <= int(compact["end_offset"])]
        if compact_candles:
            max_body = max(float(item["body"]) for item in compact_candles)
            max_range = max(float(item["range"]) for item in compact_candles)
            compact_body_ratio = max_body / avg_body if avg_body else None
            compact_range_ratio = max_range / atr if atr else None
        return {
            "same_direction_count": bull_count if demand else bear_count,
            "bull_count": bull_count,
            "bear_count": bear_count,
            "body_mult_actual": candidate_body,
            "body_mult_threshold": body_threshold,
            "body_threshold": body_threshold,
            "candidate_open": candidate.open,
            "candidate_high": candidate.high,
            "candidate_low": candidate.low,
            "candidate_close": candidate.close,
            "candidate_body": candidate_body,
            "candidate_range": candidate.high - candidate.low,
            "atr_at_candidate": atr,
            "average_body_at_candidate": avg_body,
            "momentum_body": candidate_body,
            "momentum_body_ratio": candidate_body / body_threshold if body_threshold else None,
            "momentum_candles": self._momentum_candles(demand, avg_body),
            "compact_base_candles": compact["candles"],
            "compact_base_start_offset": int(compact["start_offset"]),
            "compact_base_end_offset": int(compact["end_offset"]),
            "compact_base_start_bar_index": start_bar.index,
            "compact_base_end_bar_index": end_bar.index,
            "compact_base_start_time": start_bar.timestamp,
            "compact_base_end_time": end_bar.timestamp,
            "base_start_bar_index": start_bar.index,
            "base_end_bar_index": end_bar.index,
            "base_start_time": start_bar.timestamp,
            "base_end_time": end_bar.timestamp,
            "base_bar_count": base_bars,
            "base_detection_mode": compact["mode"],
            "compact_count": int(compact["compact_count"]),
            "compact_body_ratio": compact_body_ratio,
            "compact_range_atr_ratio": compact_range_ratio,
            "refinement_target_offset": int(target_offset),
            "refined_bar_index": target.index,
            "refined_time": target.timestamp,
            "refined_open": target.open,
            "refined_high": target.high,
            "refined_low": target.low,
            "refined_close": target.close,
            "refined_range": target.high - target.low,
            "source_anchor_offset": int(source_offset),
            "source_anchor_bar_index": source.index,
            "source_anchor_time": source.timestamp,
            "compact_search_bars_used": self.parameters["compact_search_bars"],
            "immediate_base_bars_used": self.parameters["immediate_base_bars"],
            "compact_base_min_bars_required": self.parameters["compact_base_min_bars"],
            "overlap_detected": overlap_detected,
            "overlap_decision": "ACCEPTED" if overlap_detected and bool(self.parameters["allow_overlap"]) else ("REJECTED" if overlap_detected else "NONE"),
        }

    def _create_zone(self, demand: bool, top: float, bottom: float, source_index: int, zone_id: str, bar: Candle, start_armed: bool, atr: float, avg_body: float | None = None, context: dict | None = None, candidate: Candle | None = None) -> bool:
        diagnostic = (context or {}).get("candidate_diagnostic")
        context = {key: value for key, value in (context or {}).items() if key != "candidate_diagnostic"}
        live_count = self._live_side_count(demand)
        if top <= bottom or live_count >= int(self.parameters["max_zones"]):
            self._emit_orphan(zone_id, bar, "ZONE_REJECTED", reason="invalid_bounds_or_capacity")
            self._set_candidate_outcome(diagnostic, "CAPACITY_REJECTED" if live_count >= int(self.parameters["max_zones"]) else "OTHER", "invalid_bounds_or_capacity")
            return False
        if not self._valid_width(top - bottom, atr):
            self._emit_orphan(zone_id, bar, "ZONE_REJECTED", reason="width_filter", metadata={"width": top - bottom, "atr": atr})
            self._set_candidate_outcome(diagnostic, "WIDTH_REJECTED", "width_filter")
            return False
        source = self._bars[source_index]
        self._ctx_base = (context.get("base_high"), context.get("base_low"))
        entry, stop, tp1, tp2, swing, order_top, order_bottom = self._order_levels(demand, top, bottom, source.index, context)
        candidate = candidate or bar
        buffer = self._vss3_buffer() if self._vss3_far_edge_sl() else self._buffer()
        risk = abs(entry - stop)
        metadata = {
            "pine_refinement": self.parameters["zone_refinement"],
            "momentum_direction": "DEMAND" if demand else "SUPPLY",
            "zone_confirm_delay_used": self.parameters["zone_confirm_delay"],
            "min_same_side_gap_used": self.parameters["min_same_side_gap"],
            "min_bars_after_source_used": self.parameters["min_bars_after_source"],
            "max_zone_width_atr_used": self.parameters["max_zone_width_atr"],
            "min_zone_width_atr_used": self.parameters["min_zone_width_atr"],
            "allow_overlap_used": self.parameters["allow_overlap"],
            "overlap_tolerance_used": self.parameters["overlap_tolerance"],
            "use_refinement": self.parameters["use_refinement"],
            "zone_refinement_method": self.parameters["zone_refinement"],
            "original_zone_top": top,
            "original_zone_bottom": bottom,
            "refined_zone_top": top,
            "refined_zone_bottom": bottom,
            "invalidation_method": self.parameters["invalidation"],
            "retest_cooldown_used": self.parameters["retest_cooldown"],
            "buffer_used": buffer,
            "tp1_r_used": self._tp_multiples()[0],
            "tp2_r_used": self._tp_multiples()[1],
            "indicator_version": LEBPRIME_INDICATOR_VERSION,
            **context,
            **swing,
        }
        zone = ZoneRecord(
            engine_zone_id=zone_id,
            side="DEMAND" if demand else "SUPPLY",
            source_bar_index=source.index,
            source_time=source.timestamp,
            zone_top=top,
            zone_bottom=bottom,
            created_bar_index=bar.index,
            created_time=bar.timestamp,
            symbol=self.symbol,
            timeframe=self.timeframe,
            zone_type="LEBPRIME_BOUNDARY_9",
            indicator_version=LEBPRIME_INDICATOR_VERSION,
            source_open=source.open,
            source_high=source.high,
            source_low=source.low,
            source_close=source.close,
            source_body=abs(source.close - source.open),
            source_range=source.high - source.low,
            candidate_bar_index=candidate.index,
            candidate_time=candidate.timestamp,
            candidate_open=context.get("candidate_open"),
            candidate_high=context.get("candidate_high"),
            candidate_low=context.get("candidate_low"),
            candidate_close=context.get("candidate_close"),
            candidate_body=context.get("candidate_body"),
            candidate_range=context.get("candidate_range"),
            atr_at_candidate=context.get("atr_at_candidate"),
            average_body_at_candidate=context.get("average_body_at_candidate"),
            body_threshold=context.get("body_threshold"),
            bull_count=context.get("bull_count"),
            bear_count=context.get("bear_count"),
            compact_base_start_offset=context.get("compact_base_start_offset"),
            compact_base_end_offset=context.get("compact_base_end_offset"),
            base_start_bar_index=context.get("base_start_bar_index"),
            base_end_bar_index=context.get("base_end_bar_index"),
            base_start_time=context.get("base_start_time"),
            base_end_time=context.get("base_end_time"),
            base_bar_count=context.get("base_bar_count"),
            refinement_target_offset=context.get("refinement_target_offset"),
            refined_bar_index=context.get("refined_bar_index", source.index),
            refined_time=context.get("refined_time", source.timestamp),
            refined_open=context.get("refined_open"),
            refined_high=context.get("refined_high"),
            refined_low=context.get("refined_low"),
            refined_close=context.get("refined_close"),
            refined_range=context.get("refined_range"),
            refinement_method=str(self.parameters["zone_refinement"]),
            zone_mid=(top + bottom) / 2.0,
            zone_width_price=top - bottom,
            zone_width_points=top - bottom,
            zone_width_atr=(top - bottom) / atr if atr else None,
            atr_at_source=atr,
            average_body_at_source=avg_body,
            momentum_body=context.get("momentum_body"),
            momentum_body_ratio=context.get("momentum_body_ratio"),
            momentum_count=int(self.parameters["momentum_count"]),
            momentum_span=int(self.parameters["momentum_count"]),
            compact_body_ratio=context.get("compact_body_ratio"),
            compact_range_atr_ratio=context.get("compact_range_atr_ratio"),
            confirmed_bar_index=bar.index,
            confirmed_time=bar.timestamp,
            bars_source_to_candidate=candidate.index - source.index,
            bars_candidate_to_created=bar.index - candidate.index,
            entry1=entry,
            entry2=order_bottom if demand else order_top,
            entry_price=entry,
            sl_price=stop,
            structural_swing_bar_index=swing.get("structural_swing_bar_index"),
            structural_swing_time=swing.get("structural_swing_time"),
            structural_swing_price=swing.get("structural_swing_price"),
            structural_swing_kind=swing.get("structural_swing_kind"),
            tp1_price=tp1,
            tp2_price=tp2,
            tp_price=tp2,
            risk_distance=risk,
            reward_distance=abs(tp2 - entry),
            rr=self._tp_multiples()[1],
            buffer_used=buffer,
            creation_reason="momentum_boundary_zone",
            metadata=metadata,
        )
        if self._tv_parity():
            # The chart's own levels (Pine): used only to run the zone's Pine lifecycle next to the trade.
            pine_stop, _ = self._pine_structural_stop(demand, top, bottom, source.index)
            pine_entry = top if demand else bottom
            pine_risk = abs(pine_entry - pine_stop)
            zone.metadata["pine_levels"] = {
                "entry1": pine_entry,
                "stop": pine_stop,
                "tp1": pine_entry + pine_risk * TP1_R if demand else pine_entry - pine_risk * TP1_R,
                "tp2": pine_entry + pine_risk * TP2_R if demand else pine_entry - pine_risk * TP2_R,
            }
        self._sync_open_zones()
        self._zones.append(zone)
        self._open_zones.append(zone)
        self._pool_len = len(self._zones)
        if (order_top, order_bottom) != (top, bottom):
            zone.metadata["vss3_order_top"] = order_top
            zone.metadata["vss3_order_bottom"] = order_bottom
        self._emit(zone, bar, "ZONE_CREATED")
        if start_armed:
            boundary = top if demand else bottom
            distance = abs(bar.close - boundary)
            zone.armed_bar_index = bar.index
            zone.armed_time = bar.timestamp
            zone.limit_created_bar_index = bar.index
            zone.limit_created_time = bar.timestamp
            zone.departure_price = bar.close
            zone.departure_close = bar.close
            zone.departure_boundary = boundary
            zone.departure_distance = distance
            zone.departure_distance_price = distance
            zone.departure_distance_atr = distance / atr if atr else None
            if self._vss3_too_young(candidate, bar):
                # VSS3 age rule: the LIMIT goes out once the zone is old enough (see _vss3_wait_for_age).
                zone.metadata["vss3_age_from"] = candidate.timestamp
                zone.metadata["vss3_age_from_bar"] = int(candidate.index)
            else:
                self._emit(zone, bar, "LIMIT_CREATED", price=entry)
            self._set_candidate_outcome(
                diagnostic,
                "LIMIT_CREATED",
                "limit_created",
                zone_created=True,
                limit_created=True,
                limit_created_bar_index=bar.index,
                limit_created_time=bar.timestamp,
            )
        return True

    def _queue_or_create(self, demand: bool, top: float, bottom: float, source_index: int, zone_id: str, bar: Candle, atr: float, avg_body: float | None = None, context: dict | None = None, diagnostic: dict | None = None) -> bool:
        delay = int(self.parameters["zone_confirm_delay"])
        if context is not None:
            # Market values when the candidate was found; copied onto the zone if it becomes a LIMIT.
            context.update(flatten_snapshot("candidate", self._features.snapshot()))
        self._pending.append({"demand": demand, "top": top, "bottom": bottom, "source_index": source_index, "due": bar.index + delay, "id": zone_id, "avg_body": avg_body, "context": context or {}, "candidate": bar, "diagnostic": diagnostic})
        return True

    def _process_pending(self, bar: Candle, atr: float) -> None:
        # Pine walks the hidden candidates from newest to oldest; order matters when two
        # overlapping candidates become ready on the same bar.
        remaining: list[dict] = []
        for pending in reversed(self._pending):
            demand = bool(pending["demand"])
            diagnostic = pending.get("diagnostic")
            pending_row = self._candidate_pending_row(pending, bar)
            if diagnostic is not None:
                diagnostic["confirmation_due_time"] = diagnostic.get("confirmation_due_time") or (bar.timestamp if bar.index >= int(pending["due"]) else None)
                diagnostic["pending_bars_json"].append(pending_row)
            cand = pending.get("candidate")
            if bool(self.parameters.get("reject_pretouched", False)) and cand is not None and bar.index > cand.index:
                edge = float(pending["top"]) if demand else float(pending["bottom"])
                if (bar.low <= edge) if demand else (bar.high >= edge):
                    (pending.setdefault("context", {}))["pretouched"] = True
            invalid = self._pre_limit_invalidated(bar, demand, float(pending["top"]), float(pending["bottom"]))
            if invalid:
                self._set_candidate_outcome(diagnostic, "PRE_LIMIT_INVALIDATED", "pre_limit_invalidated")
            elif bar.index >= int(pending["due"]) and self._limit_creation_ready(bar, demand, float(pending["top"]), float(pending["bottom"]), int(pending["source_index"])):
                filter_reason = self._limit_filter_reason(demand, float(pending["top"]), float(pending["bottom"]), int(pending["source_index"]), pending.get("context"))
                if filter_reason is not None:
                    self._set_candidate_outcome(diagnostic, "FILTERED", filter_reason)
                elif not self._has_overlap(demand, float(pending["top"]), float(pending["bottom"])):
                    blocked = self._live_side_count(demand) >= int(self.parameters["max_zones"]) or not self._valid_width(float(pending["top"]) - float(pending["bottom"]), atr)
                    if blocked and self._pine_zone_rules():
                        # Pine f_processPending only deletes the hidden candidate once f_createZone succeeds:
                        # a full side (30 live zones) or a width that fails at today's ATR is retried next candle.
                        remaining.append(pending)
                        continue
                    if self._live_mode() and not bool(self.parameters.get("vss3_lebprime_zones", True)):
                        self._set_candidate_outcome(diagnostic, "FILTERED", "lebprime_zones_off")
                        continue
                    if not self._vss3_trend_ok(demand):
                        self._set_candidate_outcome(diagnostic, "FILTERED", "vss3_trend_filter")
                        continue
                    self._create_zone(demand, pending["top"], pending["bottom"], pending["source_index"], pending["id"], bar, True, atr, pending.get("avg_body"), pending.get("context"), candidate=pending.get("candidate"))
                else:
                    self._set_candidate_outcome(diagnostic, "OVERLAP_REJECTED", "overlap_at_limit_creation")
            else:
                remaining.append(pending)
        self._pending = list(reversed(remaining))

    def finalize(self) -> dict:
        for pending in self._pending:
            diagnostic = pending.get("diagnostic")
            if not diagnostic or diagnostic.get("outcome"):
                continue
            rows = diagnostic.get("pending_bars_json") or []
            waited_for_departure = any(row.get("confirmation_complete") and row.get("old_enough") for row in rows)
            self._set_candidate_outcome(diagnostic, "NEVER_DEPARTED" if waited_for_departure else "END_OF_DATA_PENDING", "end_of_data")
        result = super().finalize()
        result["candidate_diagnostics"] = [dict(item) for item in self._candidate_diagnostics]
        return result

    # ------------------------------------------------------------------
    # Live broker execution model
    #
    # Mirrors what the MT5 runtime actually does with a LebPrime signal:
    #   * Entry 1 / Entry 2 are resting LIMIT orders: any touch after the
    #     LIMIT CREATED candle fills them (at the open if price gaps through).
    #   * SL and TP2 are broker-side levels that trigger on a touch, including
    #     on the candle that fills the entry.
    #   * When SL and a target are both inside one candle, SL is assumed first.
    #   * TP1 and the post-TP1 return to Entry 1 are acted on by the bot at
    #     candle close, so those exits use the candle close price.
    #   * Each entry carries half of the configured risk, so results are in R
    #     of the whole signal (both entries stopped = -1R).
    # ------------------------------------------------------------------

    def _live_mode(self) -> bool:
        return str(self.parameters.get("execution_model", EXECUTION_LIVE)) == EXECUTION_LIVE

    @staticmethod
    def _live_legs(zone: ZoneRecord) -> dict[str, dict]:
        legs = zone.metadata.get("live_legs")
        if not legs:
            legs = {
                "1": {"planned_price": float(zone.entry1 if zone.entry1 is not None else zone.entry_price), "filled": False, "fill_price": None, "fill_bar_index": None, "open_fraction": 0.0, "realized_r": 0.0, "canceled": False},
                "2": {"planned_price": float(zone.entry2), "filled": False, "fill_price": None, "fill_bar_index": None, "open_fraction": 0.0, "realized_r": 0.0, "canceled": False},
            }
            # A zone restored mid-lifecycle keeps the fills it already has.
            for leg_no, bar_index in (("1", zone.activated_bar_index), ("2", zone.entry2_activated_bar_index)):
                if bar_index is not None:
                    legs[leg_no].update({"filled": True, "fill_price": legs[leg_no]["planned_price"], "fill_bar_index": bar_index, "open_fraction": 1.0})
            zone.metadata["live_legs"] = legs
            zone.metadata["execution_model"] = EXECUTION_LIVE
        return legs

    @staticmethod
    def _limit_fill_price(bar: Candle, demand: bool, planned: float) -> float:
        if demand:
            return bar.open if bar.open < planned else planned
        return bar.open if bar.open > planned else planned

    @staticmethod
    def _stop_exit_price(bar: Candle, demand: bool, stop: float) -> float:
        if demand:
            return bar.open if bar.open < stop else stop
        return bar.open if bar.open > stop else stop

    @staticmethod
    def _target_exit_price(bar: Candle, demand: bool, target: float) -> float:
        if demand:
            return bar.open if bar.open > target else target
        return bar.open if bar.open < target else target

    def _fill_live_leg(self, zone: ZoneRecord, leg_no: str, bar: Candle, demand: bool) -> float:
        leg = self._live_legs(zone)[leg_no]
        fill = self._limit_fill_price(bar, demand, float(leg["planned_price"]))
        leg.update({"filled": True, "fill_price": fill, "fill_bar_index": bar.index, "open_fraction": 1.0})
        if leg_no == "1":
            zone.activated_bar_index = bar.index
            zone.activated_time = bar.timestamp
            zone.entry1_activated_bar_index = bar.index
            zone.entry1_activated_time = bar.timestamp
            zone.first_retest_bar_index = zone.first_retest_bar_index or bar.index
            zone.first_retest_time = zone.first_retest_time or bar.timestamp
            zone.retest_count = int(zone.retest_count or 0) + 1
            zone.activation_reason = "limit_touched"
            self._emit(zone, bar, "ENTRY1_ACTIVATED", price=fill)
        else:
            zone.entry2_activated_bar_index = bar.index
            zone.entry2_activated_time = bar.timestamp
            self._emit(zone, bar, "ENTRY2_ACTIVATED", price=fill)
        return fill

    def _close_live_legs(self, zone: ZoneRecord, exit_price: float, demand: bool, fraction: float = 1.0) -> None:
        stop = float(zone.sl_price)
        for leg in self._live_legs(zone).values():
            if not leg["filled"] or leg["open_fraction"] <= 0.0:
                continue
            sizing_price = float(leg["planned_price"])
            if self._confirm_entry():
                sizing_price = float(leg["fill_price"])  # sized on the real distance from the confirmation close
            elif str(self.parameters.get("leg_sizing", LEG_SIZING_OWN)) == LEG_SIZING_EQUAL:
                sizing_price = float(self._live_legs(zone)["1"]["planned_price"])
            risk = abs(sizing_price - stop)
            if risk <= 0.0:
                continue
            portion = float(leg["open_fraction"]) * fraction
            pnl = (exit_price - float(leg["fill_price"])) if demand else (float(leg["fill_price"]) - exit_price)
            weight = 1.0 if self._single_entry() else LEG_RISK_WEIGHT
            leg["realized_r"] = float(leg["realized_r"]) + weight * portion * pnl / risk
            leg["open_fraction"] = float(leg["open_fraction"]) - portion

    def _live_result_r(self, zone: ZoneRecord) -> float:
        return sum(float(leg["realized_r"]) for leg in self._live_legs(zone).values())

    def _finish_live(self, zone: ZoneRecord, bar: Candle, state: str, exit_price: float, event_price: float, reason: str) -> None:
        demand = zone.side == "DEMAND"
        self._close_live_legs(zone, exit_price, demand)
        zone.terminal_state = state
        zone.terminal_bar_index = bar.index
        zone.terminal_time = bar.timestamp
        zone.result_r = self._live_result_r(zone)
        zone.result_price = exit_price
        zone.exit_price = exit_price
        zone.result_points = abs(exit_price - float(zone.entry_price))
        zone.terminal_reason = reason
        if state == "TP2_HIT":
            zone.tp2_hit_bar_index = bar.index
            zone.tp2_hit_time = bar.timestamp
        elif state == "TP1_FINAL":
            zone.tp1_final_bar_index = bar.index
            zone.tp1_final_time = bar.timestamp
        self._emit(zone, bar, state, price=event_price, reason=reason)
        if state == "SL_HIT":
            self._vss3_watch_flip(zone, bar)

    def _update_excursions(self, zone: ZoneRecord, bar: Candle, demand: bool) -> None:
        risk = abs(float(zone.entry_price) - float(zone.sl_price)) if zone.entry_price is not None and zone.sl_price is not None else None
        entry = float(zone.entry_price)
        if demand:
            zone.mfe_price = max(float(zone.mfe_price) if zone.mfe_price is not None else bar.high, bar.high)
            zone.mae_price = min(float(zone.mae_price) if zone.mae_price is not None else bar.low, bar.low)
            zone.mfe_points = max(0.0, float(zone.mfe_price) - entry)
            zone.mae_points = max(0.0, entry - float(zone.mae_price))
        else:
            zone.mfe_price = min(float(zone.mfe_price) if zone.mfe_price is not None else bar.low, bar.low)
            zone.mae_price = max(float(zone.mae_price) if zone.mae_price is not None else bar.high, bar.high)
            zone.mfe_points = max(0.0, entry - float(zone.mfe_price))
            zone.mae_points = max(0.0, float(zone.mae_price) - entry)
        if risk:
            zone.mfe_r = zone.mfe_points / risk
            zone.mae_r = zone.mae_points / risk

    def _tp_multiples(self) -> tuple[float, float]:
        if not self._live_mode():
            return TP1_R, TP2_R
        return float(self.parameters.get("tp1_r", TP1_R)), float(self.parameters.get("tp2_r", TP2_R))

    def _in_blocked_beirut_window(self, bar: Candle) -> bool:
        """Optional no-trade window 15:00-17:00 Beirut time (Asia/Beirut, so summer time is handled)."""
        if str(self.parameters.get("block_beirut_window", "Off")) != "15:00-17:00":
            return False
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            local = datetime.fromisoformat(bar.timestamp).astimezone(ZoneInfo("Asia/Beirut"))
        except (ValueError, KeyError):
            return False
        return 15 <= local.hour < 17

    def _limit_filter_reason(self, demand: bool, top: float, bottom: float, source_index: int, context: dict | None = None) -> str | None:
        """Optional filters applied when a LIMIT would be created (Live broker model only; all off by default)."""
        if not self._live_mode():
            return None
        context = context or {}
        self._ctx_base = (context.get("base_high"), context.get("base_low"))
        snap = self._features.snapshot()
        if bool(self.parameters.get("require_compact_base", False)) and context.get("base_mode") == "FALLBACK_IMMEDIATE":
            return "no_real_base"
        regime = str(self.parameters.get("regime_filter", "All"))
        if regime != "All":
            h4 = snap.get("h4_trend")
            if (regime == "Bullish only" and h4 != "UP") or (regime == "Bearish only" and h4 != "DOWN"):
                return "regime_filter"
        side_rule = str(self.parameters.get("side_filter", "Both"))
        if (side_rule == "Buys only" and not demand) or (side_rule == "Sells only" and demand):
            return "side_filter"
        if bool(self.parameters.get("reject_pretouched", False)) and context.get("pretouched"):
            return "touched_before_limit"
        adx = snap.get("adx14")
        if adx is not None:
            if float(self.parameters.get("min_adx", 0.0) or 0.0) > 0.0 and float(adx) < float(self.parameters["min_adx"]):
                return "adx_low"
            if float(self.parameters.get("max_adx", 0.0) or 0.0) > 0.0 and float(adx) > float(self.parameters["max_adx"]):
                return "adx_high"
        pct = snap.get("atr14_percentile")
        if pct is not None:
            lo, hi = float(self.parameters.get("atr_pct_min", 0.0) or 0.0), float(self.parameters.get("atr_pct_max", 100.0) or 100.0)
            if float(pct) < lo or float(pct) > hi:
                return "volatility_band"
        max_spread = float(self.parameters.get("max_spread_risk", 0.0) or 0.0)
        if max_spread > 0.0 and snap.get("spread") is not None:
            entry, stop, _, _, _ = self._entry_stop_target(demand, top, bottom, self._bars[source_index].index)
            point = {"XAUUSD": 0.01, "XAGUSD": 0.001, "US30": 0.1, "USTEC": 0.1, "NAS100": 0.1, "WTI": 0.001, "EURUSD": 0.00001}.get(self.symbol, 0.0)
            risk = abs(entry - stop)
            if risk > 0 and point and float(snap["spread"]) * point / risk > max_spread:
                return "spread_too_large"
        min_room = float(self.parameters.get("min_room_r", 0.0) or 0.0)
        if min_room > 0.0:
            entry, stop, _, _, _ = self._entry_stop_target(demand, top, bottom, self._bars[source_index].index)
            risk = abs(entry - stop)
            gaps = [(float(z.zone_bottom) - entry) if demand else (entry - float(z.zone_top))
                    for z in self._sync_open_zones() if z.terminal_state is None and z.side == ("SUPPLY" if demand else "DEMAND")]
            gaps = [g for g in gaps if g > 0]
            if risk > 0 and gaps and min(gaps) / risk < min_room:
                return "no_room_to_opposing_zone"
        max_risk_atr = float(self.parameters.get("max_risk_atr", 0.0) or 0.0)
        if max_risk_atr > 0.0:
            entry, stop, _, _, _ = self._entry_stop_target(demand, top, bottom, self._bars[source_index].index)
            atr = snap.get("atr14")
            if atr and abs(entry - stop) / float(atr) > max_risk_atr:
                return "risk_too_wide"
        if self._in_blocked_beirut_window(self._bars[-1]):
            return "blocked_time_window"
        trend = str(self.parameters.get("trend_filter", "None"))
        if trend == "With H4 trend":
            h4 = snap.get("h4_trend")
            if h4 != ("UP" if demand else "DOWN"):
                return "trend_filter"
        elif trend != "None":
            dist = snap.get("ema200_dist_atr")
            if dist is not None:
                with_trend = dist > 0 if demand else dist < 0
                if (trend == "With EMA200" and not with_trend) or (trend == "Against EMA200" and with_trend):
                    return "trend_filter"
        session = str(self.parameters.get("session_filter", "All"))
        if session != "All" and snap.get("session") is not None:
            allowed = {"London + New York": {"LONDON", "LONDON_NY_OVERLAP", "NEW_YORK"}, "London only": {"LONDON", "LONDON_NY_OVERLAP"}, "London + New York, no overlap": {"LONDON", "NEW_YORK"}}.get(session)
            if allowed is not None and snap.get("session") not in allowed:
                return "session_filter"
        return None

    def _confirm_entry(self) -> bool:
        return str(self.parameters.get("entry_mode", "Limit")) in TRADER_ENTRIES

    def _single_entry(self) -> bool:
        return self._confirm_entry() or self._trail_exit() or str(self.parameters.get("entry2_mode", "Far edge")) == "Off"

    def _trail_exit(self) -> bool:
        return self._live_mode() and str(self.parameters.get("exit_mode", "Targets")) == "Trail"

    def trail_stop_price(self, zone: ZoneRecord) -> float | None:
        """Current protective stop of a Trail-exit trade (starts at the zone SL), or None."""
        if not self._trail_exit():
            return None
        value = zone.metadata.get("trail_stop")
        return float(value) if value is not None else (float(zone.sl_price) if zone.sl_price is not None else None)

    def _manage_trail(self, zone: ZoneRecord, bar: Candle, demand: bool, legs: dict, touched) -> None:
        """Trail exit: one Entry 1, broker SL at the zone SL (1R), no take profit.

        At each candle close, using only that candle and earlier ones (the new stop applies from the next candle):
          * best price reached >= be_trigger_r x risk  -> stop to Entry 1 + be_lock_r x risk (break-even);
          * best price reached >= trail_start_r x risk -> stop trails the best price (R distance, ATR, or the
            last N candles' extreme). The stop only ever moves in the trade's favour.
        The stop is a broker stop, so a touch closes the trade (at the open when price gaps through it)."""
        fill = float(legs["1"]["fill_price"])
        original = float(zone.sl_price)
        risk = abs(fill - original)
        md = zone.metadata
        current = float(md.get("trail_stop", original))
        if self._vss3_close_stop() and (current - original) * (1 if demand else -1) <= 1e-12:
            # VSS3 initial stop: until the trail has moved it, the SL acts only when a candle closes with at
            # least half its body beyond it (exit at that close); the broker holds the wider emergency stop.
            hard = self.hard_stop_price(zone)
            if hard is not None and touched(hard, True):
                exit_price = self._stop_exit_price(bar, demand, hard)
                self._finish_live(zone, bar, "SL_HIT", exit_price, hard, "Emergency broker stop")
                return
            if self._stop_confirmed(bar, demand, original):
                self._finish_live(zone, bar, "SL_HIT", bar.close, original, "Candle closed beyond SL")
                return
        elif touched(current, True):
            exit_price = self._stop_exit_price(bar, demand, current)
            moved = (current - original) * (1 if demand else -1) > 1e-12
            gain = (exit_price - fill) if demand else (fill - exit_price)
            if not moved:
                self._finish_live(zone, bar, "SL_HIT", exit_price, exit_price, "SL touched")
            elif gain <= 0.25 * risk:
                self._finish_live(zone, bar, "BE_EXIT", exit_price, current, "Stop at break-even")
            else:
                self._finish_live(zone, bar, "TRAIL_EXIT", exit_price, current, "Trailing stop")
            return
        if risk <= 0.0:
            return
        best = md.get("trail_best")
        price = bar.high if demand else bar.low
        best = price if best is None else (max(float(best), price) if demand else min(float(best), price))
        md["trail_best"] = best
        mfe_r = ((best - fill) if demand else (fill - best)) / risk
        direction = 1.0 if demand else -1.0
        new = current
        be_r = float(self.parameters.get("be_trigger_r", 0.0) or 0.0)
        if be_r > 0.0 and mfe_r >= be_r:
            level = fill + direction * float(self.parameters.get("be_lock_r", 0.0) or 0.0) * risk
            if (level - new) * direction > 0:
                new = level
        start = float(self.parameters.get("trail_start_r", 0.0) or 0.0)
        if start > 0.0 and mfe_r >= start:
            mode = str(self.parameters.get("trail_mode", "Distance R"))
            if mode == "ATR":
                atr = self._atr(14) or 0.0
                level = best - direction * float(self.parameters.get("trail_atr_mult", 2.0)) * float(atr)
            elif mode == "Candle swing":
                n = max(1, int(self.parameters.get("trail_swing_bars", 3)))
                recent = self._bars[-n:]
                level = min(item.low for item in recent) if demand else max(item.high for item in recent)
            else:
                level = best - direction * float(self.parameters.get("trail_distance_r", 1.0)) * risk
            # A stop must stay on the losing side of the current price.
            if (bar.close - level) * direction > 0 and (level - new) * direction > 0:
                new = level
        if (new - current) * direction > 1e-12:
            md["trail_stop"] = new
            md["trail_stop_moves"] = int(md.get("trail_stop_moves", 0)) + 1
            self._emit(zone, bar, "STOP_MOVED", price=new, reason="Break-even" if abs(new - fill) <= 0.3 * risk else "Trailing stop",
                       metadata={"stop": new, "best_price": best, "mfe_r": mfe_r})

    def _apply_recovery(self, zone: ZoneRecord, bar: Candle, demand: bool, legs: dict, entry1: float, touched) -> None:
        """Recovery rule: both entries filled and price climbs back to Entry 1.

        "Close E1, E2 stop to E1": Entry 1 is closed at Entry 1 (about break-even) and Entry 2's stop moves
        to Entry 1, locking its gain while it runs to the targets.
        "Close both at E1": both entries are closed at Entry 1 (Entry 2 keeps its gain).
        Checked after the stop on the same candle (stop assumed first).
        """
        mode = str(self.parameters.get("recover_mode", "Off"))
        if mode == "Off" or zone.metadata.get("recovery_active"):
            return
        leg2 = legs["2"]
        if not (legs["1"]["filled"] and leg2["filled"] and leg2["fill_bar_index"] is not None and bar.index > int(leg2["fill_bar_index"])):
            return
        if not touched(entry1, False):
            return
        if mode == "Close both at E1":
            self._finish_live(zone, bar, "BE_EXIT", entry1, entry1, "Both entries closed at Entry 1 after recovery")
            return
        self._close_live_legs_only(zone, "1", entry1, demand)
        zone.metadata["recovery_active"] = True
        zone.metadata["recovery_bar"] = bar.index

    def _close_live_legs_only(self, zone: ZoneRecord, leg_no: str, exit_price: float, demand: bool) -> None:
        leg = self._live_legs(zone)[leg_no]
        if not leg["filled"] or leg["open_fraction"] <= 0.0:
            return
        stop = float(zone.sl_price)
        sizing_price = float(self._live_legs(zone)["1"]["planned_price"]) if str(self.parameters.get("leg_sizing", LEG_SIZING_OWN)) == LEG_SIZING_EQUAL else float(leg["planned_price"])
        risk = abs(sizing_price - stop)
        if risk <= 0.0:
            return
        pnl = (exit_price - float(leg["fill_price"])) if demand else (float(leg["fill_price"]) - exit_price)
        weight = 1.0 if self._single_entry() else LEG_RISK_WEIGHT
        leg["realized_r"] = float(leg["realized_r"]) + weight * float(leg["open_fraction"]) * pnl / risk
        leg["open_fraction"] = 0.0

    def _structure_exit_reason(self, zone: ZoneRecord, bar: Candle, demand: bool) -> str | None:
        """Earlier invalidation at a candle close (the candle-close SL stays as the final stop):
        - the fill candle closes more than x R beyond Entry 1 (deep, fast entry into the zone);
        - the Nth close beyond the zone's far edge since the fill (the zone is not holding)."""
        entry1 = float(zone.entry_price)
        risk = abs(entry1 - float(zone.sl_price))
        if risk <= 0:
            return None
        depth = float(self.parameters.get("early_exit_fill_close_r", 0.0) or 0.0)
        if depth > 0.0 and bar.index == int(zone.activated_bar_index):
            moved = (bar.close - entry1) / risk if demand else (entry1 - bar.close) / risk
            if moved <= -depth:
                return f"Fill candle closed {depth}R beyond Entry 1"
        limit = int(self.parameters.get("exit_after_far_closes", 0) or 0)
        if limit > 0:
            beyond = bar.close < float(zone.zone_bottom) if demand else bar.close > float(zone.zone_top)
            if beyond:
                zone.metadata["far_edge_closes"] = int(zone.metadata.get("far_edge_closes", 0)) + 1
                if zone.metadata["far_edge_closes"] >= limit:
                    return f"{limit} closes beyond the zone's far edge"
        return None

    def _momentum_against(self, demand: bool) -> bool:
        """Failed-retest signal at a candle close: RSI(14) seen from the trade's side below the threshold
        (e.g. a BUY whose RSI has collapsed under 35 while sitting in the demand zone)."""
        threshold = float(self.parameters.get("early_exit_rsi", 0.0) or 0.0)
        rsi = self._features.snapshot().get("rsi14")
        if threshold <= 0.0 or rsi is None:
            return False
        toward = float(rsi) if demand else 100.0 - float(rsi)
        return toward < threshold

    def _apply_confirmation_stop(self, zone: ZoneRecord, bar: Candle, demand: bool, legs: dict) -> None:
        """Optional tighter stop after a close confirmation: just beyond the retest's deepest point
        instead of the zone's far side. Entry, stop and targets are re-based on the confirmation fill,
        so R is measured on the real (smaller) risk. Never wider than the original stop."""
        if str(self.parameters.get("confirm_stop", "Zone stop")) != "Retest extreme" and str(self.parameters.get("entry_mode")) == "Close confirmation":
            return
        extreme = zone.metadata.get("retest_extreme")
        atr = self._features.snapshot().get("atr14") or self._atr(14)
        if extreme is None or not atr:
            return
        fill = float(bar.close)
        buffer = float(self.parameters.get("confirm_stop_buffer_atr", 0.1) or 0.0) * float(atr)
        min_risk = float(self.parameters.get("confirm_min_risk_atr", 0.25) or 0.0) * float(atr)
        stop = float(extreme) - buffer if demand else float(extreme) + buffer
        if abs(fill - stop) < min_risk:
            stop = fill - min_risk if demand else fill + min_risk
        original = float(zone.sl_price)
        stop = max(stop, original) if demand else min(stop, original)
        risk = abs(fill - stop)
        if risk <= 0.0:
            return
        tp1_r, tp2_r = self._tp_multiples()
        zone.metadata["zone_sl_price"] = original
        zone.sl_price = stop
        zone.entry1 = fill
        zone.entry_price = fill
        legs["1"]["planned_price"] = fill
        zone.tp1_price = fill + tp1_r * risk if demand else fill - tp1_r * risk
        zone.tp2_price = fill + tp2_r * risk if demand else fill - tp2_r * risk
        zone.tp_price = zone.tp2_price

    def _trader_trigger(self, zone: ZoneRecord, bar: Candle, demand: bool, entry1: float) -> bool:
        """Entry triggers that wait for the zone to prove itself (all at a candle close):
        - Sweep reclaim: a wick through the zone's far edge, then a close back inside or above it.
        - Rejection candle: a candle that touched the zone closes with a long rejection wick (>= half its
          range) in the trade's direction, or engulfs the previous candle.
        - Break of structure: after the touch, a close beyond the highest high (lowest low for sells) made
          since the touch."""
        mode = str(self.parameters.get("entry_mode", "Limit"))
        far = float(zone.zone_bottom) if demand else float(zone.zone_top)
        md = zone.metadata
        if mode == "Sweep reclaim":
            if (bar.low < far) if demand else (bar.high > far):
                md["swept"] = True
            return bool(md.get("swept")) and ((bar.close > far) if demand else (bar.close < far)) and ((bar.close > bar.open) if demand else (bar.close < bar.open))
        if mode == "Rejection candle":
            touched_now = (bar.low <= entry1) if demand else (bar.high >= entry1)
            rng = bar.high - bar.low
            if not touched_now or rng <= 0:
                return False
            wick = (min(bar.open, bar.close) - bar.low) if demand else (bar.high - max(bar.open, bar.close))
            prev = self._bars[-2] if len(self._bars) > 1 else bar
            engulf = (bar.close > prev.high and bar.close > bar.open) if demand else (bar.close < prev.low and bar.close < bar.open)
            beyond_far = (bar.close <= far) if demand else (bar.close >= far)
            return (wick >= 0.5 * rng or engulf) and not beyond_far
        if mode == "Break of structure":
            level = md.get("bos_level")
            hit = level is not None and ((bar.close > float(level)) if demand else (bar.close < float(level)))
            # Track the swing made since the touch (excluding the current candle for the trigger).
            new = bar.high if demand else bar.low
            md["bos_level"] = new if level is None else (max(float(level), new) if demand else min(float(level), new))
            return hit and int(md.get("bars_since_test", 0)) >= 2
        return (bar.close > entry1) if demand else (bar.close < entry1)

    def _vss3_close_stop(self) -> bool:
        """VSS3 initial stop with the Trail exit: the first stop acts at candle close (Pine rule), the trail is a broker stop."""
        return self._trail_exit() and bool(self.parameters.get("vss3_close_stop", False))

    def _close_stop_mode(self) -> bool:
        if self._trail_exit():
            return False  # the trail exit always uses a touch-triggered broker SL at the zone SL
        return str(self.parameters.get("stop_rule", STOP_CLOSE)) == STOP_CLOSE

    def hard_stop_price(self, zone: ZoneRecord) -> float | None:
        """Emergency broker stop used with the candle-close SL: ``hard_stop_beyond_r`` x risk beyond the SL.

        It protects against gaps and the bot being offline, because the real SL is only acted on at
        candle close. None when the SL itself is the broker stop (touch rule) or the stop is disabled.
        """
        beyond = float(self.parameters.get("hard_stop_beyond_r", 1.0) or 0.0)
        if not (self._close_stop_mode() or self._vss3_close_stop()) or beyond <= 0.0 or zone.sl_price is None:
            return None
        entry1 = float(zone.entry1 if zone.entry1 is not None else zone.entry_price)
        stop = float(zone.sl_price)
        risk = abs(entry1 - stop)
        return stop - beyond * risk if zone.side == "DEMAND" else stop + beyond * risk

    def _manage_zone_live(self, zone: ZoneRecord, bar: Candle) -> None:
        demand = zone.side == "DEMAND"
        legs = self._live_legs(zone)
        stop = float(zone.sl_price)
        close_mode = self._close_stop_mode()
        hard_stop = self.hard_stop_price(zone)
        if hard_stop is not None:
            zone.metadata["hard_stop_price"] = hard_stop
        entry1 = float(legs["1"]["planned_price"])
        entry2 = float(legs["2"]["planned_price"])
        tp1 = float(zone.tp1_price if zone.tp1_price is not None else zone.tp_price)
        tp2 = float(zone.tp2_price if zone.tp2_price is not None else zone.tp_price)

        def touched(level: float, against: bool) -> bool:
            # against=True: price moving against the trade (entries, stop); False: in favour (targets).
            if demand:
                return bar.low <= level if against else bar.high >= level
            return bar.high >= level if against else bar.low <= level

        if zone.activated_bar_index is None:
            if bar.index <= self._trade_start_bar(zone):
                return
            if bool(self.parameters.get("cancel_on_weekend", False)) and len(self._bars) > 1:
                from datetime import datetime
                try:
                    gap = (datetime.fromisoformat(bar.timestamp) - datetime.fromisoformat(self._bars[-2].timestamp)).total_seconds()
                except ValueError:
                    gap = 0
                if gap > 36 * 3600:
                    zone.terminal_state = "CANCELED"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = 0.0
                    zone.terminal_reason = "Cancelled over the weekend"
                    self._emit(zone, bar, "CANCELED", reason=zone.terminal_reason)
                    return
            expiry = int(self.parameters.get("limit_expiry_bars", 0) or 0)
            if expiry > 0 and bar.index - self._trade_start_bar(zone) > expiry:
                # Zone expiry: an untouched LIMIT older than N candles is cancelled.
                zone.terminal_state = "CANCELED"
                zone.terminal_bar_index = bar.index
                zone.terminal_time = bar.timestamp
                zone.result_r = 0.0
                zone.terminal_reason = f"Expired after {expiry} candles without a fill"
                self._emit(zone, bar, "CANCELED", reason=zone.terminal_reason)
                return
            if self._confirm_entry():
                # Rule: enter only after price has tested the zone and a candle CLOSES back outside it.
                if touched(entry1, True):
                    zone.metadata["zone_tested"] = True
                if zone.metadata.get("zone_tested"):
                    # Deepest point of the retest so far (used by the "Retest extreme" stop).
                    prev = zone.metadata.get("retest_extreme")
                    extreme = bar.low if demand else bar.high
                    zone.metadata["retest_extreme"] = extreme if prev is None else (min(prev, extreme) if demand else max(prev, extreme))
                if zone.metadata.get("zone_tested"):
                    zone.metadata["bars_since_test"] = int(zone.metadata.get("bars_since_test", 0)) + 1
                closes_outside = self._trader_trigger(zone, bar, demand, entry1) if zone.metadata.get("zone_tested") else False
                min_rsi = float(self.parameters.get("confirm_min_rsi", 0.0) or 0.0)
                rsi_now = self._features.snapshot().get("rsi14")
                rsi_ok = min_rsi <= 0.0 or rsi_now is None or ((float(rsi_now) if demand else 100.0 - float(rsi_now)) >= min_rsi)
                max_pct = float(self.parameters.get("confirm_max_atr_pct", 100.0) or 100.0)
                pct_now = self._features.snapshot().get("atr14_percentile")
                if max_pct < 100.0 and pct_now is not None and float(pct_now) > max_pct:
                    rsi_ok = False
                if zone.metadata.get("zone_tested") and closes_outside and rsi_ok:
                    leg = legs["1"]
                    leg.update({"filled": True, "fill_price": bar.close, "fill_bar_index": bar.index, "open_fraction": 1.0})
                    zone.activated_bar_index = bar.index
                    zone.activated_time = bar.timestamp
                    zone.entry1_activated_bar_index = bar.index
                    zone.entry1_activated_time = bar.timestamp
                    zone.activation_reason = "close_confirmation"
                    self._apply_confirmation_stop(zone, bar, demand, legs)
                    self._emit(zone, bar, "ENTRY1_ACTIVATED", price=bar.close)
                    return
                if self._post_limit_invalidated(bar, demand, zone.zone_top, zone.zone_bottom):
                    zone.terminal_state = "CANCELED"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = 0.0
                    zone.terminal_reason = "Zone broken before confirmation"
                    self._emit(zone, bar, "CANCELED", reason=zone.terminal_reason)
                return
            if touched(entry1, True) and self._in_blocked_beirut_window(bar):
                zone.terminal_state = "CANCELED"
                zone.terminal_bar_index = bar.index
                zone.terminal_time = bar.timestamp
                zone.result_r = 0.0
                zone.terminal_reason = "Touched inside the blocked 15:00-17:00 Beirut window"
                self._emit(zone, bar, "CANCELED", reason=zone.terminal_reason)
                return
            if touched(entry1, True):
                self._fill_live_leg(zone, "1", bar, demand)
                if not self._single_entry() and touched(entry2, True):
                    self._fill_live_leg(zone, "2", bar, demand)
                self._update_excursions(zone, bar, demand)
                # The broker-side stop is live from the moment Entry 1 fills. With the candle-close
                # rule the SL itself is only judged from the next candle (as in Pine); the emergency
                # stop still protects the fill candle.
                broker_stop = hard_stop if close_mode else stop
                if broker_stop is not None and touched(broker_stop, True):
                    exit_price = self._stop_exit_price(bar, demand, broker_stop)
                    reason = "Emergency broker stop touched on the entry candle" if close_mode else "SL touched on the entry candle"
                    self._finish_live(zone, bar, "SL_HIT", exit_price, exit_price, reason)
                elif self._momentum_against(demand):
                    self._finish_live(zone, bar, "EARLY_EXIT", bar.close, bar.close, "Failed retest: momentum against at the fill candle close")
                elif (reason := self._structure_exit_reason(zone, bar, demand)) is not None:
                    self._finish_live(zone, bar, "EARLY_EXIT", bar.close, bar.close, reason)
                return
            approach = float(self.parameters.get("approach_cancel_atr", 0.0) or 0.0)
            atr_now = self._features.snapshot().get("atr14")
            toward = bar.close < bar.open if demand else bar.close > bar.open
            if approach > 0.0 and atr_now and toward and abs(bar.close - bar.open) >= approach * float(atr_now) and abs(bar.close - entry1) <= float(atr_now):
                # Rule: a large candle racing toward the zone, closing within 1 ATR of it, cancels the limit.
                zone.terminal_state = "CANCELED"
                zone.terminal_bar_index = bar.index
                zone.terminal_time = bar.timestamp
                zone.result_r = 0.0
                zone.terminal_reason = "Fast approach into the zone"
                self._emit(zone, bar, "CANCELED", reason=zone.terminal_reason)
                return
            if self._post_limit_invalidated(bar, demand, zone.zone_top, zone.zone_bottom):
                zone.terminal_state = "CANCELED"
                zone.terminal_bar_index = bar.index
                zone.terminal_time = bar.timestamp
                zone.result_r = 0.0
                zone.terminal_reason = "Zone invalidated before activation"
                self._emit(zone, bar, "CANCELED", reason="Zone invalidated before activation")
            return

        if bar.index <= int(zone.activated_bar_index):
            return
        if self._trail_exit():
            self._update_excursions(zone, bar, demand)
            self._manage_trail(zone, bar, demand, legs, touched)
            return
        if zone.metadata.get("be_armed_after_bar") is not None and bar.index > int(zone.metadata["be_armed_after_bar"]):
            zone.metadata["be_armed"] = True
        self._update_excursions(zone, bar, demand)
        # Recovery rule (after Entry 1 was closed at Entry 1): Entry 2's stop now sits at Entry 1.
        if zone.metadata.get("recovery_active") and touched(entry1, True):
            exit_price = self._stop_exit_price(bar, demand, entry1)
            self._finish_live(zone, bar, "TP1_FINAL" if zone.tp1_hit_bar_index is not None else "BE_EXIT", exit_price, entry1, "Entry 2 stopped at Entry 1 after recovery")
            return
        # Rule: break-even. Once a candle has reached be_trigger_r, the stop sits at Entry 1 from the next candle.
        if zone.metadata.get("be_armed") and touched(entry1, True):
            exit_price = self._stop_exit_price(bar, demand, entry1)
            self._finish_live(zone, bar, "BE_EXIT", exit_price, entry1, "Stop at break-even")
            return
        be_trigger = float(self.parameters.get("be_trigger_r", 0.0) or 0.0)
        if be_trigger > 0.0 and not zone.metadata.get("be_armed"):
            risk1 = abs(entry1 - stop)
            reached = bar.high >= entry1 + be_trigger * risk1 if demand else bar.low <= entry1 - be_trigger * risk1
            if reached:
                zone.metadata["be_armed_after_bar"] = bar.index

        if zone.tp1_hit_bar_index is None:
            if not self._single_entry() and not legs["2"]["filled"] and not legs["2"]["canceled"] and touched(entry2, True):
                self._fill_live_leg(zone, "2", bar, demand)
            if close_mode and hard_stop is not None and touched(hard_stop, True):
                exit_price = self._stop_exit_price(bar, demand, hard_stop)
                self._finish_live(zone, bar, "SL_HIT", exit_price, exit_price, "Emergency broker stop")
            elif not close_mode and touched(stop, True):
                exit_price = self._stop_exit_price(bar, demand, stop)
                self._finish_live(zone, bar, "SL_HIT", exit_price, exit_price, "SL touched")
            elif touched(tp2, False):
                zone.tp1_hit_bar_index = bar.index
                zone.tp1_hit_time = bar.timestamp
                self._emit(zone, bar, "TP1_HIT", price=tp1)
                exit_price = self._target_exit_price(bar, demand, tp2)
                self._finish_live(zone, bar, "TP2_HIT", exit_price, tp2, "TP2")
            elif touched(tp1, False):
                zone.tp1_hit_bar_index = bar.index
                zone.tp1_hit_time = bar.timestamp
                if not legs["2"]["filled"]:
                    legs["2"]["canceled"] = True
                # Default: the runtime closes the TP1 share after the TP1 candle closes (at the close).
                # "Broker orders": that share is its own position with TP at TP1, so it fills at TP1.
                broker_tp1 = str(self.parameters.get("tp1_execution", "Bot at candle close")) == "Broker orders"
                partial_price = self._target_exit_price(bar, demand, tp1) if broker_tp1 else bar.close
                self._close_live_legs(zone, partial_price, demand, fraction=float(self.parameters.get("tp1_close_fraction", 0.5)))
                zone.metadata["tp1_partial_price"] = partial_price
                self._emit(zone, bar, "TP1_HIT", price=tp1)
            elif close_mode and self._stop_confirmed(bar, demand, stop):
                # Pine rule: a candle closes with at least half its body beyond the SL; the bot exits at that close.
                self._finish_live(zone, bar, "SL_HIT", bar.close, stop, "Candle closed beyond SL")
            if zone.terminal_state is None and zone.tp1_hit_bar_index is None:
                window = int(self.parameters.get("early_exit_bars", 1) or 0)
                if window > 0 and bar.index - int(zone.activated_bar_index) < window and self._momentum_against(demand):
                    self._finish_live(zone, bar, "EARLY_EXIT", bar.close, bar.close, "Failed retest: momentum against after the fill")
                    return
                if (reason := self._structure_exit_reason(zone, bar, demand)) is not None:
                    self._finish_live(zone, bar, "EARLY_EXIT", bar.close, bar.close, reason)
                    return
                self._apply_recovery(zone, bar, demand, legs, entry1, touched)
            return

        if bar.index <= int(zone.tp1_hit_bar_index):
            return
        broker_stop = hard_stop if close_mode else stop
        if broker_stop is not None and touched(broker_stop, True):
            exit_price = self._stop_exit_price(bar, demand, broker_stop)
            reason = "Remaining position hit the emergency broker stop after TP1" if close_mode else "Remaining position stopped at SL after TP1"
            self._finish_live(zone, bar, "TP1_FINAL", exit_price, tp1, reason)
        elif touched(tp2, False):
            exit_price = self._target_exit_price(bar, demand, tp2)
            self._finish_live(zone, bar, "TP2_HIT", exit_price, tp2, "TP2")
        elif touched(entry1, True) and str(self.parameters.get("tp1_execution", "Bot at candle close")) == "Broker orders":
            # After TP1 the runner's broker stop sits at Entry 1, so a return fills exactly there.
            self._finish_live(zone, bar, "TP1_FINAL", self._stop_exit_price(bar, demand, entry1), tp1, "Runner stopped at Entry 1 after TP1")
        elif touched(entry1, True) or (close_mode and self._stop_confirmed(bar, demand, stop)):
            self._finish_live(zone, bar, "TP1_FINAL", bar.close, tp1, "Price returned to Entry 1 after TP1; closed at candle close")

    # ------------------------------------------------------------------
    # VSS3 pieces (Live model)
    # ------------------------------------------------------------------

    @staticmethod
    def _trade_start_bar(zone: ZoneRecord) -> int:
        """Candle whose close placed the LIMIT (the VSS3 age rule can place it after the zone was armed)."""
        placed = zone.metadata.get("vss3_limit_bar")
        return int(placed) if placed is not None else int(zone.limit_created_bar_index)

    def _vss3_too_young(self, candidate: Candle, bar: Candle) -> bool:
        """VSS3 age rule: is the zone younger than ``vss3_min_zone_age_bars`` candles at this candle's close?

        Measured in time, as VSS3 does (the replica compares bar times): the candle must open at least
        N x timeframe after the candidate candle opened, so a daily break or weekend counts as elapsed time.
        Falls back to counting candles when the timestamps or timeframe cannot be read."""
        min_age = int(self.parameters.get("vss3_min_zone_age_bars", 0) or 0) if self._live_mode() else 0
        if min_age <= 0:
            return False
        tf_minutes = self._timeframe_minutes()
        try:
            from datetime import datetime

            elapsed = (datetime.fromisoformat(bar.timestamp) - datetime.fromisoformat(candidate.timestamp)).total_seconds() / 60.0
        except (TypeError, ValueError):
            tf_minutes = 0
        if tf_minutes <= 0:
            return bar.index - candidate.index < min_age
        return elapsed < min_age * tf_minutes - 1e-9

    def _vss3_wait_for_age(self, zone: ZoneRecord, bar: Candle) -> bool:
        """VSS3 age rule. True while the zone's LIMIT is still held back (nothing else to do this candle).

        The LIMIT goes out at the close of the first candle where the zone is old enough (``_vss3_too_young``,
        counted from the candidate candle). Until then a close beyond the far edge cancels the zone, as it would
        cancel a resting LIMIT."""
        age_from = zone.metadata.get("vss3_age_from")
        if age_from is None or zone.metadata.get("vss3_limit_bar") is not None or zone.activated_bar_index is not None:
            return False
        demand = zone.side == "DEMAND"
        if bar.index <= int(zone.limit_created_bar_index):
            return True
        if self._post_limit_invalidated(bar, demand, zone.zone_top, zone.zone_bottom):
            zone.terminal_state = "CANCELED"
            zone.terminal_bar_index = bar.index
            zone.terminal_time = bar.timestamp
            zone.result_r = 0.0
            zone.terminal_reason = "Zone invalidated before it was old enough for the LIMIT (VSS3 age rule)"
            self._emit(zone, bar, "CANCELED", reason=zone.terminal_reason)
            return True
        candidate = Candle(int(zone.metadata.get("vss3_age_from_bar", zone.candidate_bar_index or 0)), str(age_from), 0.0, 0.0, 0.0, 0.0)
        if not self._vss3_too_young(candidate, bar):
            zone.metadata["vss3_limit_bar"] = bar.index
            zone.metadata["vss3_limit_time"] = bar.timestamp
            self._emit(zone, bar, "LIMIT_CREATED", price=float(zone.entry1), reason="VSS3 age rule: zone old enough")
        return True

    def _vss3_extra_zone(self, demand: bool, top: float, bottom: float, bar: Candle, *, zone_type: str, zone_id: str,
                         source: Candle, entry: float, atr: float | None, metadata: dict) -> ZoneRecord | None:
        """Create and arm an extra VSS3 zone (type A, type B or flip): LIMIT at ``entry``, stop beyond the far edge
        plus the VSS3 buffer, managed by the normal Live-model trade rules from the next candle.
        None (no zone) when the H4 trend filter blocks that side."""
        if not self._vss3_trend_ok(demand):
            return None
        buffer = self._vss3_buffer()
        stop = bottom - buffer if demand else top + buffer
        risk = abs(entry - stop)
        tp1_r, tp2_r = self._tp_multiples()
        tp1 = entry + risk * tp1_r if demand else entry - risk * tp1_r
        tp2 = entry + risk * tp2_r if demand else entry - risk * tp2_r
        zone = ZoneRecord(
            engine_zone_id=zone_id,
            side="DEMAND" if demand else "SUPPLY",
            source_bar_index=source.index,
            source_time=source.timestamp,
            zone_top=top,
            zone_bottom=bottom,
            created_bar_index=bar.index,
            created_time=bar.timestamp,
            symbol=self.symbol,
            timeframe=self.timeframe,
            zone_type=zone_type,
            indicator_version=LEBPRIME_INDICATOR_VERSION,
            is_flipped=zone_type == VSS3_FLIP,
            parent_zone_id=metadata.get("vss3_parent_zone_id"),
            source_open=source.open,
            source_high=source.high,
            source_low=source.low,
            source_close=source.close,
            candidate_bar_index=bar.index,
            candidate_time=bar.timestamp,
            zone_mid=(top + bottom) / 2.0,
            zone_width_price=top - bottom,
            zone_width_points=top - bottom,
            zone_width_atr=(top - bottom) / atr if atr else None,
            atr_at_source=atr,
            confirmed_bar_index=bar.index,
            confirmed_time=bar.timestamp,
            armed_bar_index=bar.index,
            armed_time=bar.timestamp,
            limit_created_bar_index=bar.index,
            limit_created_time=bar.timestamp,
            entry1=entry,
            entry2=bottom if demand else top,
            entry_price=entry,
            sl_price=stop,
            structural_swing_kind="VSS3_FAR_EDGE",
            tp1_price=tp1,
            tp2_price=tp2,
            tp_price=tp2,
            risk_distance=risk,
            reward_distance=abs(tp2 - entry),
            rr=tp2_r,
            buffer_used=buffer,
            departure_price=bar.close,
            departure_close=bar.close,
            departure_boundary=entry,
            departure_distance=abs(bar.close - entry),
            departure_distance_price=abs(bar.close - entry),
            creation_reason=zone_type.lower(),
            metadata={"vss3_extra": True, "pine_state": VSS3_EXTRA_STATE, "indicator_version": LEBPRIME_INDICATOR_VERSION, **metadata},
        )
        self._sync_open_zones()
        self._zones.append(zone)
        self._open_zones.append(zone)
        self._pool_len = len(self._zones)
        self._emit(zone, bar, "ZONE_CREATED")
        self._emit(zone, bar, "LIMIT_CREATED", price=entry)
        return zone

    def _vss3_extra_id(self, demand: bool, bar: Candle, tag: str) -> str:
        """Deterministic id for an extra zone: prefix-TF-side-MMDD-<tag><HHMM> (+ a counter for repeats)."""
        base = self._zone_id(demand, bar)
        prefix = base.rsplit("-", 1)[0]
        stamp = bar.timestamp[11:16].replace(":", "")
        zone_id = f"{prefix}-{tag}{stamp}"
        taken = {zone.engine_zone_id for zone in self._sync_open_zones()}
        n = 1
        while (zone_id if n == 1 else f"{zone_id}{n}") in taken:
            n += 1
        return zone_id if n == 1 else f"{zone_id}{n}"

    @staticmethod
    def _epoch_seconds(timestamp: str) -> int:
        from datetime import datetime, timezone

        value = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return int(value.timestamp())

    @staticmethod
    def _vss3_merge_type_a(zones: list[list], now: int, a: float) -> list[list]:
        """The replica's merge pass (nsim._run "combine"), same result, without restarting the scan from the top.

        The replica repeatedly takes the first overlapping pair in (i, j) order, disables both, appends their
        union (clamped to 1 x ATR around its middle) and starts again from the top. Pairs of zones that existed
        before a merge keep their (non-)overlap, so after merging at position p only the new zone can pair with a
        zone before p (and it is the last index, so it is that zone's first partner); from p on the scan goes on."""
        tol = a / 100.0
        cap = a * VSS3_TYPE_A_MAX_ATR

        def overlap(za: list, zb: list) -> bool:
            xa = za[3] if za[3] >= 0 else now
            xb = zb[3] if zb[3] >= 0 else now
            return min(xa, xb) - max(za[2], zb[2]) > 0 and min(za[0], zb[0]) + tol - (max(za[1], zb[1]) - tol) > 0

        def merge(za: list, zb: list) -> None:
            za[5] = zb[5] = True
            top, bottom = max(za[0], zb[0]), min(za[1], zb[1])
            width = top - bottom
            if width > cap:
                d = width - cap
                top -= d / 2.0
                bottom += d / 2.0
            kill = max(za[3], zb[3])
            zones.append([top, bottom, min(za[2], zb[2]), kill if kill > 0 else -1, za[4], False])

        p = 0
        while p < len(zones) and len(zones) < 399:
            za = zones[p]
            partner = None
            if not za[5]:
                for zb in zones:
                    if zb is not za and not zb[5] and zb[4] == za[4] and overlap(za, zb):
                        partner = zb
                        break
            if partner is None:
                p += 1
                continue
            merge(za, partner)
            # Only the new (last) zone can pair with a zone before p; the first such zone merges with it next.
            while len(zones) < 399:
                new = zones[-1]
                hit = next((x for x in range(p) if not zones[x][5] and zones[x][4] == new[4] and overlap(zones[x], new)), None)
                if hit is None:
                    break
                merge(zones[hit], new)
                p = hit
            p += 1
        return zones

    def set_h4_bars(self, close_times: list[int], closes: list[float]) -> None:
        """Real closed H4 candles for the trend filter (the live service fetches them from MT5).

        ``close_times`` are the candles' close times (epoch seconds, ascending). EMA50 / EMA200 are computed
        once here (each seeded with the SMA of its first N closes); ``_vss3_trend_ok`` then uses the last H4
        candle that had closed by the close of the candle being processed, so history replays see no future H4."""
        fast: list[float | None] = []
        slow: list[float | None] = []
        state = {50: [0.0, None], 200: [0.0, None]}
        for n, close in enumerate(closes, start=1):
            for length, out in ((50, fast), (200, slow)):
                total, value = state[length]
                if value is None:
                    total += float(close)
                    if n >= length:
                        value = total / length
                else:
                    value = value + 2.0 / (length + 1) * (float(close) - value)
                state[length] = [total, value]
                out.append(value)
        self._vss3_h4_ext = {"t": [int(t) for t in close_times], "fast": fast, "slow": slow}

    def _vss3_trend_from_h4_bars(self, demand: bool) -> bool | None:
        """Trend from the fetched H4 candles, or None (use the candles built here) when none cover this candle."""
        ext = self.__dict__.get("_vss3_h4_ext")
        if not ext or not ext["t"] or not self._bars:
            return None
        from bisect import bisect_right

        try:
            bar_end = self._epoch_seconds(self._bars[-1].timestamp) + (self._timeframe_minutes() or 1) * 60
        except ValueError:
            return None
        idx = bisect_right(ext["t"], bar_end) - 1
        if idx < 0 or ext["fast"][idx] is None or ext["slow"][idx] is None:
            return None
        fast, slow = ext["fast"][idx], ext["slow"][idx]
        return fast > slow if demand else fast < slow

    def _vss3_trend_ok(self, demand: bool) -> bool:
        """H4 trend filter (``vss3_trend_filter``, Live model): buys only while the H4 EMA50 is above the H4 EMA200,
        sells only while it is below. H4 candles are built from this timeframe's closed candles (UTC 00/04/08/...
        by candle open time); an H4 candle counts only once the candle that ends it has closed, so no look-ahead.
        Until 200 H4 closes exist nothing is allowed."""
        if not self._live_mode() or not bool(self.parameters.get("vss3_trend_filter", False)):
            return True
        external = self._vss3_trend_from_h4_bars(demand)
        if external is not None:
            return external
        st = self.__dict__.get("_vss3_h4")
        if st is None:
            st = self._vss3_h4 = {"next": 0, "bucket": None, "close": None, "n": 0, "fast": None, "slow": None, "sum_f": 0.0, "sum_s": 0.0, "closes": []}
        tf_seconds = (self._timeframe_minutes() or 1) * 60
        while st["next"] < len(self._bars):
            item = self._bars[st["next"]]
            st["next"] += 1
            try:
                t = self._epoch_seconds(item.timestamp)
            except ValueError:
                continue
            bucket = t // 14400
            if st["bucket"] is not None and bucket != st["bucket"] and st["close"] is not None:
                self._vss3_h4_close(st, st["close"])          # previous H4 candle ended without a candle reaching its end
            st["bucket"] = bucket
            st["close"] = item.close
            if t + tf_seconds >= (bucket + 1) * 14400:
                self._vss3_h4_close(st, item.close)          # this closed candle ends the H4 candle
                st["close"] = None
                st["bucket"] = None
        if st["fast"] is None or st["slow"] is None:
            return False
        return st["fast"] > st["slow"] if demand else st["fast"] < st["slow"]

    @staticmethod
    def _vss3_h4_close(st: dict, close: float) -> None:
        """One closed H4 candle into EMA50 / EMA200 (each seeded with the SMA of its first N closes)."""
        st["n"] += 1
        for key, total, length in (("fast", "sum_f", 50), ("slow", "sum_s", 200)):
            if st[key] is None:
                st[total] += close
                if st["n"] >= length:
                    st[key] = st[total] / length
            else:
                alpha = 2.0 / (length + 1)
                st[key] = st[key] + alpha * (close - st[key])

    def _vss3_detect_type_a(self, bar: Candle) -> None:
        """VSS3 type A zone: a port of the replica's default zone (vss3match nsim._run, "A" settings) run on each
        closed candle. Raw zones (30 per side, newest first) are found when the last 4 candles are all momentum
        candles of one direction (body >= 0.5 x SMA(20) body), at most once per 5 candles per side: the zone is
        the candle 5 back, clamped to 1 x ATR(20) around its middle. A body below a buy zone's bottom (above a
        sell zone's top) kills it. Each candle the live zones are re-merged (same side, overlapping in time and
        price within ATR/100). A zone at least 10 candles old prints once: a candle wholly beyond it that closes
        at least ``vss3_type_a_min_dist_pct`` % away -> LIMIT at the near edge, stop beyond the far edge + buffer."""
        if not self._live_mode() or not bool(self.parameters.get("vss3_type_a_zones", False)):
            return
        st = self.__dict__.setdefault("_vss3_a", None)
        if st is None:
            from collections import deque

            st = self._vss3_a = {"D": [], "S": [], "lastD": -10**9, "lastS": -10**9, "seenD": deque(maxlen=400), "seenS": deque(maxlen=400)}
        a = self._atr(20)
        ab = self._sma_body(20)
        if a is None or ab is None or len(self._bars) <= VSS3_TYPE_A_BOFF:
            return
        try:
            now_t = self._epoch_seconds(bar.timestamp)
        except ValueError:
            return
        i = bar.index
        bull = bear = 0
        for item in self._bars[-VSS3_TYPE_A_SPAN:]:
            if abs(item.close - item.open) >= ab * VSS3_TYPE_A_MULT:
                if item.close > item.open:
                    bull += 1
                else:
                    bear += 1
        source = self._bars[-1 - VSS3_TYPE_A_BOFF]
        for side, count in (("D", bull), ("S", bear)):
            if count >= VSS3_TYPE_A_SPAN and i - st["last" + side] > VSS3_TYPE_A_SPACING:
                st["last" + side] = i
                top, bottom = source.high, source.low
                width = top - bottom
                if width > a * VSS3_TYPE_A_MAX_ATR:
                    d = width - a * VSS3_TYPE_A_MAX_ATR
                    top -= d / 2.0
                    bottom += d / 2.0
                st[side].insert(0, [top, bottom, self._epoch_seconds(source.timestamp), -1])
                del st[side][VSS3_TYPE_A_CAP:]
        for z in st["D"]:
            if z[3] < 0 and min(bar.open, bar.close) < z[1]:
                z[3] = now_t
        for z in st["S"]:
            if z[3] < 0 and max(bar.open, bar.close) > z[0]:
                z[3] = now_t
        # [top, bottom, start, kill, type (0 buy / 1 sell), disabled]
        zones = [[z[0], z[1], z[2], z[3], 0, False] for z in st["D"]] + [[z[0], z[1], z[2], z[3], 1, False] for z in st["S"]]
        zones = self._vss3_merge_type_a(zones, now_t + 1, a)
        tf_minutes = self._timeframe_minutes() or 1
        min_age = VSS3_TYPE_A_MIN_AGE_BARS * 60 * tf_minutes
        dist = float(self.parameters.get("vss3_type_a_min_dist_pct", 0.15))
        for top, bottom, start, kill, typ, disabled in zones:
            if disabled or kill >= 0 or now_t - start < min_age or not bar.close:
                continue
            seen = st["seenS"] if typ else st["seenD"]
            if start in seen:
                continue
            if typ:
                printed = bar.high < bottom and bar.close < bottom and abs(bar.close - bottom) / bar.close * 100.0 >= dist
            else:
                printed = bar.low > top and bar.close > top and abs(bar.close - top) / bar.close * 100.0 >= dist
            if not printed:
                continue
            seen.append(start)
            demand = typ == 0
            self._vss3_extra_zone(demand, top, bottom, bar, zone_type=VSS3_TYPE_A, zone_id=self._vss3_extra_id(demand, bar, "VA"),
                                  source=bar, entry=top if demand else bottom, atr=a, metadata={"vss3_piece": "type_a", "vss3_zone_start": start})

    def _vss3_detect_type_b(self, bar: Candle) -> None:
        """VSS3 type B zone (the replica's "first of 4"): the last four candles all close the same way and the
        candle before them closed the other way. The zone is the first of the four: from its low up by
        ``vss3_type_b_width_pct`` % (buy) or from its high down (sell). A LIMIT is placed only on this candle,
        and only if it closes completely beyond the zone by at least ``vss3_type_b_min_dist_pct`` %.
        As in the replica (no body threshold), a candle that does not close up counts as a down candle."""
        if not self._live_mode() or not bool(self.parameters.get("vss3_type_b_zones", False)):
            return
        if len(self._bars) < VSS3_TYPE_B_RUN + 1:
            return
        run = self._bars[-VSS3_TYPE_B_RUN:]
        before = self._bars[-VSS3_TYPE_B_RUN - 1]
        base = run[0]
        ups = sum(1 for item in run if item.close > item.open)
        if ups == VSS3_TYPE_B_RUN and before.close < before.open:
            demand = True
        elif ups == 0 and before.close > before.open:
            demand = False
        else:
            return
        try:
            from datetime import datetime

            span = (datetime.fromisoformat(bar.timestamp) - datetime.fromisoformat(base.timestamp)).total_seconds() / 60.0
        except ValueError:
            return
        tf_minutes = self._timeframe_minutes()
        if tf_minutes and span > (VSS3_TYPE_B_RUN - 1) * tf_minutes + 1e-9:
            return  # a gap (weekend, daily break, missing candles) inside the run: the replica never prints it
        pct = float(self.parameters.get("vss3_type_b_width_pct", 0.033)) / 100.0
        if demand:
            bottom = base.low
            top = bottom + bottom * pct
            killed = min(bar.open, bar.close) < bottom
            beyond = bar.low > top and bar.close > top
            edge = top
        else:
            top = base.high
            bottom = top - top * pct
            killed = max(bar.open, bar.close) > top
            beyond = bar.high < bottom and bar.close < bottom
            edge = bottom
        if killed or not beyond or not bar.close:
            return
        if abs(bar.close - edge) / abs(bar.close) * 100.0 < float(self.parameters.get("vss3_type_b_min_dist_pct", 0.15)):
            return
        self._vss3_extra_zone(demand, top, bottom, bar, zone_type=VSS3_TYPE_B, zone_id=self._vss3_extra_id(demand, bar, "VB"),
                              source=base, entry=edge, atr=self._atr(20), metadata={"vss3_piece": "type_b"})

    def _timeframe_minutes(self) -> int:
        tf = str(self.timeframe).upper()
        try:
            if tf.startswith("M"):
                return int(tf[1:])
            if tf.startswith("H"):
                return 60 * int(tf[1:])
        except ValueError:
            return 0
        return 0

    def _vss3_watch_flip(self, zone: ZoneRecord, bar: Candle) -> None:
        """A trade stopped at its first stop: watch its zone for a VSS3 flip (not for flips themselves)."""
        if not self._live_mode() or not bool(self.parameters.get("vss3_flips", False)) or zone.zone_type == VSS3_FLIP:
            return
        md = zone.metadata or {}
        top = float(md.get("vss3_order_top", zone.zone_top))
        bottom = float(md.get("vss3_order_bottom", zone.zone_bottom))
        self._vss3_flip_watch.append({"zone_id": zone.engine_zone_id, "demand": zone.side == "DEMAND", "top": top, "bottom": bottom, "from_bar": bar.index})

    def _vss3_check_flips(self, bar: Candle) -> None:
        """VSS3 flip: after a buy zone's trade was stopped, the first candle (from the stop candle on) that is
        completely below the zone and closes at least ``vss3_flip_dist_pct`` % under it places a SELL LIMIT at
        the zone's bottom, stop above its top + the VSS3 buffer (mirror for sell zones). A candle body back above
        the zone's top (below the bottom for sells) first ends the watch without a flip."""
        if not self._vss3_flip_watch:
            return
        dist = float(self.parameters.get("vss3_flip_dist_pct", 0.10))
        keep: list[dict] = []
        for item in self._vss3_flip_watch:
            if bar.index < int(item["from_bar"]):
                keep.append(item)
                continue
            if bar.index - int(item["from_bar"]) >= VSS3_FLIP_WATCH_MAX_BARS:
                continue
            top, bottom = float(item["top"]), float(item["bottom"])
            if item["demand"]:
                if max(bar.open, bar.close) > top:
                    continue
                printed = bar.high < bottom and bar.close < bottom and bar.close and (bottom - bar.close) / bar.close * 100.0 >= dist
            else:
                if min(bar.open, bar.close) < bottom:
                    continue
                printed = bar.low > top and bar.close > top and bar.close and (bar.close - top) / bar.close * 100.0 >= dist
            if not printed:
                keep.append(item)
                continue
            flip_demand = not item["demand"]
            entry = top if flip_demand else bottom  # the old zone's far edge = the flipped zone's near edge
            self._vss3_extra_zone(flip_demand, top, bottom, bar, zone_type=VSS3_FLIP, zone_id=self._vss3_extra_id(flip_demand, bar, "VF"),
                                  source=bar, entry=entry, atr=self._atr(20),
                                  metadata={"vss3_piece": "flip", "vss3_parent_zone_id": item["zone_id"]})
        self._vss3_flip_watch = keep

    def _prune_open_zones(self) -> None:
        self._open_zones = [zone for zone in self._sync_open_zones() if self._zone_needs_work(zone)]

    def _expire_outside_window(self, bar: Candle) -> None:
        """Zone window: a freshly loaded TradingView chart only detects zones in its last N candles
        (Pine ``inScanRange``), so a zone found N or more candles ago is not on the chart any more."""
        window = int(self.parameters.get("zone_window_bars", 0) or 0)
        if window <= 0:
            return
        cutoff = bar.index - window
        self._sync_open_zones()
        self._pending = [item for item in self._pending if int(item["candidate"].index) > cutoff]
        for zone in self._open_zones:
            found = zone.candidate_bar_index if zone.candidate_bar_index is not None else zone.created_bar_index
            if found is None or int(found) > cutoff:
                continue
            reason = f"Zone found more than {window} candles ago (outside the chart window)"
            if self._tv_parity() and zone.metadata.get("pine_state") is None:
                zone.metadata["pine_state"] = "EXPIRED"
                zone.metadata["pine_state_bar_index"] = bar.index
            if zone.terminal_state is None and (not self._live_mode() or zone.activated_bar_index is None):
                # An unfilled LIMIT leaves with its zone; an open trade keeps running under its own exit rules.
                zone.terminal_state = "EXPIRED"
                zone.terminal_bar_index = bar.index
                zone.terminal_time = bar.timestamp
                zone.result_r = 0.0
                zone.terminal_reason = reason
                self._emit(zone, bar, "EXPIRED", reason=reason)
        self._prune_open_zones()

    def _pine_lifecycle(self, zone: ZoneRecord, bar: Candle) -> None:
        """Pine SECTION 12 for one armed zone, kept apart from the trade (TradingView parity in the Live model).

        Only decides when the chart's zone ends: CANCELED (close beyond before the retest), SL (half the body
        closes beyond the Pine SL), TP2, or TP1 FINAL (back to Entry 1 / Pine SL after TP1)."""
        if zone.metadata.get("pine_state") is not None or zone.limit_created_bar_index is None:
            return
        demand = zone.side == "DEMAND"
        top, bottom = float(zone.zone_top), float(zone.zone_bottom)
        levels = zone.metadata.get("pine_levels") or {}
        state = zone.metadata.setdefault("pine", {"activated_bar": None, "tp1_bar": None})

        def finish(result: str) -> None:
            zone.metadata["pine_state"] = result
            zone.metadata["pine_state_bar_index"] = bar.index
            zone.metadata["pine_state_time"] = bar.timestamp

        if state["activated_bar"] is None:
            old_enough = bar.index - int(zone.source_bar_index) >= int(self.parameters["min_bars_after_source"])
            after_arming = bar.index > int(zone.limit_created_bar_index)
            overlaps = bar.high >= bottom and bar.low <= top
            prev = self._bars[-2] if len(self._bars) >= 2 else None
            approached = (prev.low > top if demand else prev.high < bottom) if prev else False
            if old_enough and after_arming and overlaps and approached:
                state["activated_bar"] = bar.index
            elif self._post_limit_invalidated(bar, demand, top, bottom):
                finish("CANCELED")
            return
        if bar.index <= int(state["activated_bar"]):
            return
        entry1, stop = float(levels["entry1"]), float(levels["stop"])
        tp1, tp2 = float(levels["tp1"]), float(levels["tp2"])
        tp1_touched = bar.high >= tp1 if demand else bar.low <= tp1
        tp2_touched = bar.high >= tp2 if demand else bar.low <= tp2
        if state["tp1_bar"] is None:
            if tp2_touched:
                finish("TP2_HIT")
            elif tp1_touched:
                state["tp1_bar"] = bar.index
            elif self._stop_confirmed(bar, demand, stop):
                finish("SL_HIT")
        elif bar.index > int(state["tp1_bar"]):
            returned = bar.low <= entry1 if demand else bar.high >= entry1
            if tp2_touched:
                finish("TP2_HIT")
            elif returned or self._stop_confirmed(bar, demand, stop):
                finish("TP1_FINAL")

    def _manage_zones(self, bar: Candle) -> None:
        self._sync_open_zones()
        if self._live_mode():
            parity = self._tv_parity()
            for zone in list(self._open_zones):
                if parity:
                    self._pine_lifecycle(zone, bar)
                if not zone.terminal_state and zone.limit_created_bar_index is not None:
                    if self._vss3_wait_for_age(zone, bar):
                        continue
                    self._manage_zone_live(zone, bar)
            self._vss3_check_flips(bar)
            self._prune_open_zones()
            return
        self._manage_zones_pine(bar)
        self._prune_open_zones()

    def _manage_zones_pine(self, bar: Candle) -> None:
        for zone in list(self._open_zones):
            if zone.terminal_state:
                continue
            demand = zone.side == "DEMAND"
            invalid_after_created = self._post_limit_invalidated(bar, demand, zone.zone_top, zone.zone_bottom)
            if zone.limit_created_bar_index is None:
                continue
            if zone.activated_bar_index is None:
                old_enough = bar.index - zone.source_bar_index >= int(self.parameters["min_bars_after_source"])
                after_arming = bar.index > int(zone.limit_created_bar_index)
                overlaps = bar.high >= zone.zone_bottom and bar.low <= zone.zone_top
                prev = self._bars[-2] if len(self._bars) >= 2 else None
                approached = (prev.low > zone.zone_top if demand else prev.high < zone.zone_bottom) if prev else False
                retest = old_enough and after_arming and overlaps and approached
                if retest:
                    zone.activated_bar_index = bar.index
                    zone.activated_time = bar.timestamp
                    zone.entry1_activated_bar_index = bar.index
                    zone.entry1_activated_time = bar.timestamp
                    zone.first_retest_bar_index = zone.first_retest_bar_index or bar.index
                    zone.first_retest_time = zone.first_retest_time or bar.timestamp
                    zone.retest_count = int(zone.retest_count or 0) + 1
                    zone.activation_reason = "qualified_retest"
                    self._emit(zone, bar, "ENTRY1_ACTIVATED", price=zone.entry_price)
                    entry2 = float(zone.entry2)
                    entry2_touched = bar.low <= entry2 if demand else bar.high >= entry2
                    if entry2_touched:
                        zone.entry2_activated_bar_index = bar.index
                        zone.entry2_activated_time = bar.timestamp
                        self._emit(zone, bar, "ENTRY2_ACTIVATED", price=entry2)
                elif invalid_after_created:
                    zone.terminal_state = "CANCELED"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = 0.0
                    zone.terminal_reason = "Zone invalidated before activation"
                    self._emit(zone, bar, "CANCELED", reason="Zone invalidated before activation")
                continue
            if bar.index <= int(zone.activated_bar_index):
                continue
            risk = abs(float(zone.entry_price) - float(zone.sl_price)) if zone.entry_price is not None and zone.sl_price is not None else None
            entry = float(zone.entry_price)
            if demand:
                zone.mfe_price = max(float(zone.mfe_price) if zone.mfe_price is not None else bar.high, bar.high)
                zone.mae_price = min(float(zone.mae_price) if zone.mae_price is not None else bar.low, bar.low)
                zone.mfe_points = max(0.0, float(zone.mfe_price) - entry)
                zone.mae_points = max(0.0, entry - float(zone.mae_price))
            else:
                zone.mfe_price = min(float(zone.mfe_price) if zone.mfe_price is not None else bar.low, bar.low)
                zone.mae_price = max(float(zone.mae_price) if zone.mae_price is not None else bar.high, bar.high)
                zone.mfe_points = max(0.0, entry - float(zone.mfe_price))
                zone.mae_points = max(0.0, float(zone.mae_price) - entry)
            if risk:
                zone.mfe_r = zone.mfe_points / risk
                zone.mae_r = zone.mae_points / risk
            tp1 = float(zone.tp1_price if zone.tp1_price is not None else zone.tp_price)
            tp2 = float(zone.tp2_price if zone.tp2_price is not None else zone.tp_price)
            if zone.entry2_activated_bar_index is None and zone.tp1_hit_bar_index is None:
                entry2 = float(zone.entry2)
                entry2_touched = bar.low <= entry2 if demand else bar.high >= entry2
                if entry2_touched:
                    zone.entry2_activated_bar_index = bar.index
                    zone.entry2_activated_time = bar.timestamp
                    self._emit(zone, bar, "ENTRY2_ACTIVATED", price=entry2)
            tp1_touched = bar.high >= tp1 if demand else bar.low <= tp1
            tp2_touched = bar.high >= tp2 if demand else bar.low <= tp2
            if zone.tp1_hit_bar_index is None:
                if tp2_touched:
                    zone.tp1_hit_bar_index = bar.index
                    zone.tp1_hit_time = bar.timestamp
                    self._emit(zone, bar, "TP1_HIT", price=tp1)
                    zone.tp2_hit_bar_index = bar.index
                    zone.tp2_hit_time = bar.timestamp
                    zone.terminal_state = "TP2_HIT"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = TP2_R
                    zone.result_price = tp2
                    zone.exit_price = tp2
                    zone.result_points = abs(tp2 - entry)
                    zone.terminal_reason = "TP2"
                    self._emit(zone, bar, "TP2_HIT", price=tp2)
                elif tp1_touched:
                    zone.tp1_hit_bar_index = bar.index
                    zone.tp1_hit_time = bar.timestamp
                    self._emit(zone, bar, "TP1_HIT", price=tp1)
                elif self._stop_confirmed(bar, demand, float(zone.sl_price)):
                    zone.terminal_state = "SL_HIT"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = -1.0
                    zone.result_price = float(zone.sl_price)
                    zone.exit_price = zone.result_price
                    zone.result_points = abs(float(zone.result_price) - entry)
                    zone.terminal_reason = "SL"
                    self._emit(zone, bar, "SL_HIT", price=zone.result_price)
            elif bar.index > int(zone.tp1_hit_bar_index):
                returned_to_entry1 = bar.low <= entry if demand else bar.high >= entry
                old_stop_confirmed = self._stop_confirmed(bar, demand, float(zone.sl_price))
                if tp2_touched:
                    zone.tp2_hit_bar_index = bar.index
                    zone.tp2_hit_time = bar.timestamp
                    zone.terminal_state = "TP2_HIT"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = TP2_R
                    zone.result_price = tp2
                    zone.exit_price = tp2
                    zone.result_points = abs(tp2 - entry)
                    zone.terminal_reason = "TP2"
                    self._emit(zone, bar, "TP2_HIT", price=tp2)
                elif returned_to_entry1 or old_stop_confirmed:
                    zone.tp1_final_bar_index = bar.index
                    zone.tp1_final_time = bar.timestamp
                    zone.terminal_state = "TP1_FINAL"
                    zone.terminal_bar_index = bar.index
                    zone.terminal_time = bar.timestamp
                    zone.result_r = TP1_R
                    zone.result_price = tp1
                    zone.exit_price = tp1
                    zone.result_points = abs(tp1 - entry)
                    zone.terminal_reason = "Price returned to Entry 1 after TP1" if returned_to_entry1 else "Price reached the previous Stop Loss condition after TP1"
                    self._emit(zone, bar, "TP1_FINAL", price=tp1, reason=zone.terminal_reason)

    def _emit(self, zone: ZoneRecord, bar: Candle, event_type: str, *, price: float | None = None, reason: str | None = None, metadata: dict | None = None) -> None:
        super()._emit(zone, bar, event_type, price=price, reason=reason, metadata=metadata)
        moment = EVENT_MOMENTS.get(event_type)
        if moment is not None:
            # Record the market values at this lifecycle moment (closed candle, no look-ahead).
            zone.metadata.update(flatten_snapshot(moment, self._features.snapshot()))
            if moment == "exit":
                zone.metadata["exit_reason"] = zone.terminal_reason or event_type
                legs = zone.metadata.get("live_legs") or {}
                for leg_no, leg in legs.items():
                    zone.metadata[f"entry{leg_no}_fill_price"] = leg.get("fill_price")
                    zone.metadata[f"entry{leg_no}_result_r"] = round(float(leg.get("realized_r") or 0.0), 4)

    def run(self, frame) -> dict:
        # Pine's inScanRange needs last_bar_index, which is only known for a complete dataset.
        self._last_bar_index = len(frame) - 1
        return super().run(frame)

    def _in_scan_range(self, bar: Candle) -> bool:
        """Pine ``inScanRange``: only the last ``history_bars`` chart bars may create zones (opt-in)."""
        scan_from = getattr(self, "_scan_from_index", None)
        if scan_from is not None and bar.index < int(scan_from):
            return False
        last = getattr(self, "_last_bar_index", None)
        if not bool(self.parameters.get("apply_history_window", False)) or last is None:
            return True
        return bar.index > last - int(self.parameters["history_bars"])

    def process_bar(self, bar: Candle) -> None:
        self._bars.append(bar)
        self._update_swings()
        self._features.update(bar)
        body_len = int(self.parameters["body_len"])
        atr_len = int(self.parameters["atr_len"])
        avg_body = self._sma_body(body_len)
        atr = self._atr(atr_len)
        if avg_body is None or atr is None:
            return
        self._expire_outside_window(bar)
        history_required = int(self.parameters["momentum_count"]) + int(self.parameters["compact_search_bars"]) + 2
        recent = self._bars[-int(self.parameters["momentum_count"]):]
        bull_count = sum(1 for item in recent if self._is_momentum(item, avg_body, True)) if bar.index >= int(self.parameters["momentum_count"]) - 1 else 0
        bear_count = sum(1 for item in recent if self._is_momentum(item, avg_body, False)) if bar.index >= int(self.parameters["momentum_count"]) - 1 else 0
        can_detect = bar.index >= history_required and self._in_scan_range(bar)
        bull_qual = bull_count >= int(self.parameters["momentum_count"])
        bear_qual = bear_count >= int(self.parameters["momentum_count"])
        bull_edge = can_detect and bull_qual and not self._prev_bull_qual
        bear_edge = can_detect and bear_qual and not self._prev_bear_qual
        if self.parameters["leg_reset_mode"] == "Any opposite close":
            if bar.close < bar.open:
                self._bull_leg = False
            if bar.close > bar.open:
                self._bear_leg = False
        else:
            if self._is_momentum(bar, avg_body, False):
                self._bull_leg = False
            if self._is_momentum(bar, avg_body, True):
                self._bear_leg = False
        day = bar.timestamp[:10]
        if self._last_day and day != self._last_day:
            self._sequence = 0
        self._last_day = day
        if bull_edge and not self._bull_leg:
            same_side_spacing_ok = self._last_demand_candidate is None or bar.index - self._last_demand_candidate >= int(self.parameters["min_same_side_gap"])
            if same_side_spacing_ok:
                raw_top, raw_bottom, source_offset, target_offset, compact = self._bounds(True, avg_body, atr)
                top, bottom = self._clamp_zone_bounds(raw_top, raw_bottom, atr)
                zone_id = self._zone_id(True, bar)
                width_ok = self._valid_width(top - bottom, atr)
                overlap = self._has_overlap(True, top, bottom)
                context = self._zone_context(True, bar, source_offset, target_offset, compact, avg_body, atr, bull_count, bear_count, overlap)
                context.update({"raw_zone_top": raw_top, "raw_zone_bottom": raw_bottom, "clamped_zone_top": top, "clamped_zone_bottom": bottom,
                                "base_high": self._range_high(int(compact["start_offset"]), int(compact["end_offset"])),
                                "base_low": self._range_low(int(compact["start_offset"]), int(compact["end_offset"])), "base_mode": compact["mode"]})
                if self._live_mode() and float(self.parameters.get("vss3_width_clamp_atr", 0.0) or 0.0) > 0.0:
                    context["vss3_atr20"] = self._atr(20)
                diagnostic = self._new_candidate_diagnostic(True, raw_top, raw_bottom, top, bottom, max(0, len(self._bars) - 1 - source_offset), target_offset, compact, zone_id, bar, atr, context, same_side_spacing_ok=True, initial_overlap_ok=not overlap, width_ok=width_ok)
                context["candidate_diagnostic"] = diagnostic
                if width_ok and not overlap:
                    if self._queue_or_create(True, top, bottom, max(0, len(self._bars) - 1 - source_offset), zone_id, bar, atr, avg_body, context, diagnostic):
                        self._sequence += 1
                        self._last_demand_candidate = bar.index
                else:
                    reason = "overlap" if overlap else "width_filter"
                    self._emit_orphan(zone_id, bar, "ZONE_REJECTED", reason=reason, metadata={**context, "width": top - bottom, "atr": atr})
                    self._set_candidate_outcome(diagnostic, "OVERLAP_REJECTED" if overlap else "WIDTH_REJECTED", reason)
            else:
                raw_top, raw_bottom, source_offset, target_offset, compact = self._bounds(True, avg_body, atr)
                top, bottom = self._clamp_zone_bounds(raw_top, raw_bottom, atr)
                zone_id = self._zone_id(True, bar)
                width_ok = self._valid_width(top - bottom, atr)
                overlap = self._has_overlap(True, top, bottom)
                context = self._zone_context(True, bar, source_offset, target_offset, compact, avg_body, atr, bull_count, bear_count, overlap)
                context.update({"raw_zone_top": raw_top, "raw_zone_bottom": raw_bottom, "clamped_zone_top": top, "clamped_zone_bottom": bottom,
                                "base_high": self._range_high(int(compact["start_offset"]), int(compact["end_offset"])),
                                "base_low": self._range_low(int(compact["start_offset"]), int(compact["end_offset"])), "base_mode": compact["mode"]})
                diagnostic = self._new_candidate_diagnostic(True, raw_top, raw_bottom, top, bottom, max(0, len(self._bars) - 1 - source_offset), target_offset, compact, zone_id, bar, atr, context, same_side_spacing_ok=False, initial_overlap_ok=not overlap, width_ok=width_ok)
                self._set_candidate_outcome(diagnostic, "OTHER", "same_side_spacing")
            self._bull_leg = True
        if bear_edge and not self._bear_leg:
            same_side_spacing_ok = self._last_supply_candidate is None or bar.index - self._last_supply_candidate >= int(self.parameters["min_same_side_gap"])
            if same_side_spacing_ok:
                raw_top, raw_bottom, source_offset, target_offset, compact = self._bounds(False, avg_body, atr)
                top, bottom = self._clamp_zone_bounds(raw_top, raw_bottom, atr)
                zone_id = self._zone_id(False, bar)
                width_ok = self._valid_width(top - bottom, atr)
                overlap = self._has_overlap(False, top, bottom)
                context = self._zone_context(False, bar, source_offset, target_offset, compact, avg_body, atr, bull_count, bear_count, overlap)
                context.update({"raw_zone_top": raw_top, "raw_zone_bottom": raw_bottom, "clamped_zone_top": top, "clamped_zone_bottom": bottom,
                                "base_high": self._range_high(int(compact["start_offset"]), int(compact["end_offset"])),
                                "base_low": self._range_low(int(compact["start_offset"]), int(compact["end_offset"])), "base_mode": compact["mode"]})
                if self._live_mode() and float(self.parameters.get("vss3_width_clamp_atr", 0.0) or 0.0) > 0.0:
                    context["vss3_atr20"] = self._atr(20)
                diagnostic = self._new_candidate_diagnostic(False, raw_top, raw_bottom, top, bottom, max(0, len(self._bars) - 1 - source_offset), target_offset, compact, zone_id, bar, atr, context, same_side_spacing_ok=True, initial_overlap_ok=not overlap, width_ok=width_ok)
                context["candidate_diagnostic"] = diagnostic
                if width_ok and not overlap:
                    if self._queue_or_create(False, top, bottom, max(0, len(self._bars) - 1 - source_offset), zone_id, bar, atr, avg_body, context, diagnostic):
                        self._sequence += 1
                        self._last_supply_candidate = bar.index
                else:
                    reason = "overlap" if overlap else "width_filter"
                    self._emit_orphan(zone_id, bar, "ZONE_REJECTED", reason=reason, metadata={**context, "width": top - bottom, "atr": atr})
                    self._set_candidate_outcome(diagnostic, "OVERLAP_REJECTED" if overlap else "WIDTH_REJECTED", reason)
            else:
                raw_top, raw_bottom, source_offset, target_offset, compact = self._bounds(False, avg_body, atr)
                top, bottom = self._clamp_zone_bounds(raw_top, raw_bottom, atr)
                zone_id = self._zone_id(False, bar)
                width_ok = self._valid_width(top - bottom, atr)
                overlap = self._has_overlap(False, top, bottom)
                context = self._zone_context(False, bar, source_offset, target_offset, compact, avg_body, atr, bull_count, bear_count, overlap)
                context.update({"raw_zone_top": raw_top, "raw_zone_bottom": raw_bottom, "clamped_zone_top": top, "clamped_zone_bottom": bottom,
                                "base_high": self._range_high(int(compact["start_offset"]), int(compact["end_offset"])),
                                "base_low": self._range_low(int(compact["start_offset"]), int(compact["end_offset"])), "base_mode": compact["mode"]})
                diagnostic = self._new_candidate_diagnostic(False, raw_top, raw_bottom, top, bottom, max(0, len(self._bars) - 1 - source_offset), target_offset, compact, zone_id, bar, atr, context, same_side_spacing_ok=False, initial_overlap_ok=not overlap, width_ok=width_ok)
                self._set_candidate_outcome(diagnostic, "OTHER", "same_side_spacing")
            self._bear_leg = True
        self._prev_bull_qual = bull_qual
        self._prev_bear_qual = bear_qual
        self._process_pending(bar, atr)
        if can_detect:
            self._vss3_detect_type_a(bar)
            self._vss3_detect_type_b(bar)
        self._manage_zones(bar)
