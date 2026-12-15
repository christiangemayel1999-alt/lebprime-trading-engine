"""VSS3 pieces on the V1 LebPrime engine (Live model): far-edge stop, 1 ATR width clamp, zone age gate, type B
zones and flips. Each switch on its own; all off must be the plain V1 engine, unchanged."""

from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd

from services.indicator_lab.lebprime_engine import VSS3_FLIP, VSS3_TYPE_B, LebPrimeEngine
from services.indicator_lab.models import Candle, ZoneRecord
from services.indicator_lab.parameter_registry import default_parameters
from services.lebprime_live import LebPrimeLiveService
from services.lebprime_live.service import VSS3_LIVE_DEFAULTS

# The V1 live parameters (deployed config) without the VSS3 pieces.
V1 = {"execution_model": "Live broker", "gold_buffer": 1.0, "us30_buffer": 30.0, "nas_buffer": 15.0, "silver_buffer": 0.1, "wti_buffer": 0.15,
      "forex_buffer": 0.0005, "tv_zone_parity": True, "zone_window_bars": 500, "entry2_mode": "Off", "stop_rule": "Price touch",
      "exit_mode": "Trail", "be_trigger_r": 0, "trail_start_r": 1, "trail_mode": "ATR", "trail_atr_mult": 1}
ALL_OFF = {"vss3_far_edge_sl": False, "vss3_width_clamp_atr": 0.0, "vss3_min_zone_age_bars": 0, "vss3_type_b_zones": False, "vss3_flips": False}
ALL_ON = {"vss3_far_edge_sl": True, "vss3_width_clamp_atr": 1.0, "vss3_min_zone_age_bars": 10, "vss3_type_b_zones": True, "vss3_flips": True}

# sha256 of every zone, order level, event and result of the engine BEFORE the VSS3 pieces existed (main 4e0e2be),
# on the two random walks below. "All off" must reproduce it exactly.
V1_MAIN_FINGERPRINT = "66bc955b2b2a165eba0f2114e0cd00799272556bc8db66650306687aae05c94e"


def _walk(bars: int, seed: int, start: float, step: float, wick: float, freq: str = "5min") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = start + rng.normal(0, step, bars).cumsum()
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) + rng.random(bars) * wick
    low = np.minimum(open_, close) - rng.random(bars) * wick
    times = pd.date_range("2025-01-02", periods=bars, freq=freq, tz="UTC")
    return pd.DataFrame({"timestamp_utc": times.strftime("%Y-%m-%dT%H:%M:%S+00:00"), "open": open_.round(2), "high": high.round(2), "low": low.round(2), "close": close.round(2)})


def _fingerprint(extra: dict) -> tuple[str, int, list[LebPrimeEngine]]:
    h = hashlib.sha256()
    limits = 0
    engines = []
    for sym, tf, seed, start, step, wick in (("XAUUSD", "M5", 11, 2000.0, 1.2, 0.8), ("US30", "M1", 7, 40000.0, 12.0, 8.0)):
        eng = LebPrimeEngine({**default_parameters("LEBPRIME"), **V1, **extra}, symbol=sym, timeframe=tf)
        eng.run(_walk(6000, seed, start, step, wick))
        engines.append(eng)
        for z in eng.zones():
            h.update(repr((z.engine_zone_id, z.side, z.zone_top, z.zone_bottom, z.limit_created_bar_index, z.entry1, z.entry2, z.sl_price, z.tp1_price,
                           z.tp2_price, z.activated_bar_index, z.terminal_state, z.terminal_bar_index, z.result_r)).encode())
            limits += z.limit_created_bar_index is not None
        for e in eng.events():
            h.update(repr((e.zone_engine_id, e.bar_index, e.event_type, e.price)).encode())
    return h.hexdigest(), limits, engines


# ------------------------------------------------------------------ all off = plain V1

def test_all_switches_off_reproduces_v1_exactly():
    for extra in ({}, ALL_OFF):
        digest, limits, _ = _fingerprint(extra)
        assert limits == 176
        assert digest == V1_MAIN_FINGERPRINT, extra


def test_switches_change_the_orders_when_on():
    digest, _, engines = _fingerprint(ALL_ON)
    assert digest != V1_MAIN_FINGERPRINT
    types = {z.zone_type for eng in engines for z in eng.zones()}
    assert VSS3_TYPE_B in types


def test_service_turns_the_pieces_on_by_default_and_config_can_turn_them_off(tmp_path):
    base = {"lebprime_v3_4_0": {"enabled": False, "execution_mode": "DRY", "symbols": ["XAUUSD"], "timeframes": ["M1"],
                                "parameters": {"gold_buffer": 1.0}, "rollover_guard": {"enabled": False}}}
    service = LebPrimeLiveService(base, tmp_path / "a.db", connector_factory=lambda mapping: None, risk_state={})
    params = service.contexts["XAUUSD-M1"].engine.parameters
    assert {name: params[name] for name in VSS3_LIVE_DEFAULTS} == VSS3_LIVE_DEFAULTS == ALL_ON
    base["lebprime_v3_4_0"]["parameters"].update(ALL_OFF)
    service = LebPrimeLiveService(base, tmp_path / "b.db", connector_factory=lambda mapping: None, risk_state={})
    params = service.contexts["XAUUSD-M1"].engine.parameters
    assert {name: params[name] for name in ALL_OFF} == ALL_OFF



def test_parameters_by_timeframe_turns_the_trend_filter_off_for_m1_to_m5_only(tmp_path):
    base = {"lebprime_v3_4_0": {"enabled": False, "execution_mode": "DRY", "symbols": ["XAUUSD", "US30"],
                                "timeframes": ["M1", "M3", "M5", "M15", "H1"],
                                "parameters": {"gold_buffer": 1.0, "vss3_trend_filter": True},
                                "parameters_by_timeframe": {tf: {"vss3_trend_filter": False} for tf in ("M1", "M3", "5min")},
                                "rollover_guard": {"enabled": False}}}
    service = LebPrimeLiveService(base, tmp_path / "t.db", connector_factory=lambda mapping: None, risk_state={})
    trend = {key: ctx.engine.parameters["vss3_trend_filter"] for key, ctx in service.contexts.items()}
    assert trend == {f"{s}-{tf}": tf in ("M15", "H1") for s in ("XAUUSD", "US30") for tf in ("M1", "M3", "M5", "M15", "H1")}
    assert service.contexts["XAUUSD-M1"].engine.parameters["gold_buffer"] == 1.0
    assert base["lebprime_v3_4_0"]["parameters"]["vss3_trend_filter"] is True

# ------------------------------------------------------------------ a) far-edge stop

def _engine(symbol: str = "XAUUSD", **extra) -> LebPrimeEngine:
    return LebPrimeEngine({**default_parameters("LEBPRIME"), **V1, **ALL_OFF, **extra}, symbol=symbol, timeframe="M5")


def test_far_edge_stop_uses_the_vss3_buffer_per_symbol():
    for symbol, buffer in (("XAUUSD", 2.0), ("XAGUSD", 0.048), ("US30", 20.0), ("NAS100", 20.0), ("USTEC", 20.0), ("WTI", 0.14), ("EURUSD", 0.00045)):
        eng = _engine(symbol, vss3_far_edge_sl=True)
        entry, stop, tp1, tp2, swing = eng._entry_stop_target(True, 100.0, 99.0, 0)
        assert entry == 100.0 and abs(stop - (99.0 - buffer)) < 1e-12 and swing["structural_swing_kind"] == "VSS3_FAR_EDGE"
        entry, stop, *_ = eng._entry_stop_target(False, 100.0, 99.0, 0)
        assert entry == 99.0 and abs(stop - (100.0 + buffer)) < 1e-12


def test_far_edge_stop_ignores_the_swing_after_the_zone():
    eng = _engine("XAUUSD")
    eng._swing_lows = [(5, "t5", 97.0)]                     # a swing low 2 below the zone, after it
    assert eng._entry_stop_target(True, 100.0, 99.0, 0)[1] == 96.0   # V1: swing 97 - gold buffer 1
    eng = _engine("XAUUSD", vss3_far_edge_sl=True)
    eng._swing_lows = [(5, "t5", 97.0)]
    assert eng._entry_stop_target(True, 100.0, 99.0, 0)[1] == 97.0   # VSS3: far edge 99 - 2


# ------------------------------------------------------------------ b) width clamp

def test_width_clamp_shrinks_the_order_zone_around_its_middle():
    eng = _engine("XAUUSD", vss3_width_clamp_atr=1.0)
    entry, stop, tp1, tp2, swing, top, bottom = eng._order_levels(True, 100.0, 98.0, 0, {"vss3_atr20": 1.0})
    assert (top, bottom) == (99.5, 98.5) and entry == 99.5
    assert stop == 97.0                                       # far-edge stop off: V1 stop from the unclamped zone (98 - 1)
    assert abs(tp1 - (entry + (entry - stop))) < 1e-12
    eng = _engine("XAUUSD", vss3_width_clamp_atr=1.0, vss3_far_edge_sl=True)
    entry, stop, *_ = eng._order_levels(False, 100.0, 98.0, 0, {"vss3_atr20": 1.0})
    assert entry == 98.5 and stop == 101.5                    # clamped top 99.5 + 2
    # narrow enough: untouched
    assert eng._order_levels(True, 100.0, 99.5, 0, {"vss3_atr20": 1.0})[5:] == (100.0, 99.5)


def test_width_clamp_keeps_the_chart_zone_and_moves_the_order():
    frame = _walk(6000, 11, 2000.0, 1.2, 0.8)
    plain = LebPrimeEngine({**default_parameters("LEBPRIME"), **V1}, symbol="XAUUSD", timeframe="M5")
    plain.run(frame)
    clamp = LebPrimeEngine({**default_parameters("LEBPRIME"), **V1, "vss3_width_clamp_atr": 1.0}, symbol="XAUUSD", timeframe="M5")
    clamp.run(frame)
    a = {z.engine_zone_id: z for z in plain.zones() if z.limit_created_bar_index is not None}
    b = {z.engine_zone_id: z for z in clamp.zones() if z.limit_created_bar_index is not None}
    assert set(a) == set(b)                                   # same chart zones
    clamped = [k for k in a if (a[k].zone_top, a[k].zone_bottom) == (b[k].zone_top, b[k].zone_bottom) and b[k].metadata.get("vss3_order_top") is not None]
    assert clamped
    for k in clamped:
        z = b[k]
        assert z.metadata["vss3_order_top"] - z.metadata["vss3_order_bottom"] <= z.metadata["vss3_atr20"] + 1e-9
        assert z.entry1 == (z.metadata["vss3_order_top"] if z.side == "DEMAND" else z.metadata["vss3_order_bottom"])


# ------------------------------------------------------------------ c) zone age

def _ts(i: int, gap_after: int | None = None, gap_minutes: int = 0) -> str:
    """M5 candle times; optional hole (daily break) after candle ``gap_after``."""
    extra = gap_minutes if gap_after is not None and i > gap_after else 0
    return (pd.Timestamp("2025-01-02T00:00:00+00:00") + pd.Timedelta(minutes=5 * i + extra)).isoformat()


def _armed_zone(eng: LebPrimeEngine, candidate_index: int, armed_index: int) -> ZoneRecord:
    eng._bars = [Candle(i, _ts(i), 101.0, 101.5, 100.5, 101.0) for i in range(armed_index + 1)]
    eng._create_zone(True, 100.0, 99.0, 0, "Z", eng._bars[-1], True, 1.0, 0.5, {}, candidate=eng._bars[candidate_index])
    return eng._zones[-1]


def test_age_gate_holds_the_limit_until_the_zone_is_10_candles_old():
    eng = _engine("XAUUSD", vss3_min_zone_age_bars=10)
    zone = _armed_zone(eng, candidate_index=5, armed_index=8)       # departed at age 3
    assert not any(e.event_type == "LIMIT_CREATED" for e in eng.events())
    for i in range(9, 20):
        bar = Candle(i, _ts(i), 100.2, 100.6, 99.8, 100.3) if i in (12, 16) else Candle(i, _ts(i), 101.0, 101.5, 100.5, 101.0)
        eng._bars.append(bar)
        eng._manage_zones(bar)
    limits = [e for e in eng.events() if e.event_type == "LIMIT_CREATED"]
    assert [e.bar_index for e in limits] == [15]                  # candidate 5 + 10
    assert zone.activated_bar_index == 16                         # the touch at 12 was before the LIMIT; 16 fills


def test_age_gate_off_or_old_enough_places_the_limit_at_once():
    eng = _engine("XAUUSD")
    _armed_zone(eng, candidate_index=5, armed_index=8)
    assert [e.bar_index for e in eng.events() if e.event_type == "LIMIT_CREATED"] == [8]
    eng = _engine("XAUUSD", vss3_min_zone_age_bars=10)
    _armed_zone(eng, candidate_index=5, armed_index=17)
    assert [e.bar_index for e in eng.events() if e.event_type == "LIMIT_CREATED"] == [17]


def test_age_gate_counts_time_like_vss3():
    eng = _engine("XAUUSD", vss3_min_zone_age_bars=10)
    zone = _armed_zone(eng, candidate_index=5, armed_index=8)
    for i in range(9, 14):                                      # a 60-minute break after candle 9 = 12 M5 candles of time
        bar = Candle(i, _ts(i, gap_after=9, gap_minutes=60), 101.0, 101.5, 100.5, 101.0)
        eng._bars.append(bar)
        eng._manage_zones(bar)
    assert [e.bar_index for e in eng.events() if e.event_type == "LIMIT_CREATED"] == [10]   # 10 x 5 min after the candidate opened


def test_age_gate_cancels_a_zone_broken_while_waiting():
    eng = _engine("XAUUSD", vss3_min_zone_age_bars=10)
    zone = _armed_zone(eng, candidate_index=5, armed_index=8)
    bar = Candle(9, _ts(9), 99.5, 99.6, 98.0, 98.5)   # closes below the far edge 99
    eng._bars.append(bar)
    eng._manage_zones(bar)
    assert zone.terminal_state == "CANCELED"
    assert not any(e.event_type == "LIMIT_CREATED" for e in eng.events())


# ------------------------------------------------------------------ d) type B zones

def _run_bars(eng: LebPrimeEngine, bars: list[tuple], start: str = "2025-01-02T10:00:00+00:00", minutes: int = 5) -> list[Candle]:
    t0 = pd.Timestamp(start)
    flat = [(100.0, 100.3, 99.7, 100.1) if i % 2 else (100.1, 100.4, 99.8, 100.0) for i in range(30)]
    out = []
    for i, (o, h, l, c) in enumerate(flat + bars):
        bar = Candle(i, (t0 + pd.Timedelta(minutes=minutes * i)).isoformat(), o, h, l, c)
        eng.process_bar(bar)
        out.append(bar)
    return out


RUN_UP = [(100.2, 100.3, 99.5, 99.6),      # opposite (down) candle
          (99.6, 99.9, 99.55, 99.8),       # 1st up candle = base: low 99.55
          (99.8, 100.0, 99.7, 99.95),
          (99.95, 100.1, 99.9, 100.05),
          (100.05, 100.4, 100.0, 100.35)]  # 4th up candle, low 100.0 > zone top, close 0.29% above it
# same shape, but the 4th candle closes only 0.137 % above the zone top (99.583)
NEAR = [(100.2, 100.3, 99.5, 99.6), (99.56, 99.62, 99.55, 99.60), (99.60, 99.66, 99.59, 99.64), (99.64, 99.70, 99.63, 99.68), (99.68, 99.74, 99.67, 99.72)]


def test_type_b_zone_first_of_four_after_an_opposite_candle():
    eng = _engine("XAUUSD", vss3_type_b_zones=True)
    bars = _run_bars(eng, RUN_UP)
    b = [z for z in eng.zones() if z.zone_type == VSS3_TYPE_B]
    assert len(b) == 1
    z = b[0]
    assert z.side == "DEMAND" and z.zone_bottom == 99.55 and abs(z.zone_top - 99.55 * 1.00033) < 1e-9
    assert z.entry1 == z.zone_top and abs(z.sl_price - (99.55 - 2.0)) < 1e-9
    assert z.limit_created_bar_index == bars[-1].index and z.source_bar_index == bars[-4].index
    assert z.metadata["pine_state"] == "VSS3_EXTRA" and not eng._zone_on_chart(z)       # not a LebPrime chart zone
    assert [e.event_type for e in eng.events() if e.zone_engine_id == z.engine_zone_id] == ["ZONE_CREATED", "LIMIT_CREATED"]


def test_type_b_needs_the_opposite_candle_distance_and_no_gap():
    no_opposite = [(99.5, 99.7, 99.4, 99.6)] + RUN_UP[1:]          # candle before the run is also up
    wick_in = RUN_UP[:-1] + [(100.05, 100.4, 99.56, 100.35)]       # 4th candle's wick back inside the zone
    doji = RUN_UP[:2] + [(99.8, 100.0, 99.7, 99.8)] + RUN_UP[3:]    # a flat candle breaks the run (counts as down)
    for bars in (no_opposite, wick_in, doji, NEAR):
        eng = _engine("XAUUSD", vss3_type_b_zones=True)
        _run_bars(eng, bars)
        assert not [z for z in eng.zones() if z.zone_type == VSS3_TYPE_B]
    eng = _engine("XAUUSD", vss3_type_b_zones=True)                # same candles, but a 2-hour hole inside the run
    t0 = pd.Timestamp("2025-01-02T10:00:00+00:00")
    for i, (o, h, l, c) in enumerate([(100.0, 100.3, 99.7, 100.1)] * 30 + RUN_UP):
        ts = t0 + pd.Timedelta(minutes=5 * i) + (pd.Timedelta(hours=2) if i >= 33 else pd.Timedelta(0))
        eng.process_bar(Candle(i, ts.isoformat(), o, h, l, c))
    assert not [z for z in eng.zones() if z.zone_type == VSS3_TYPE_B]
    eng = _engine("XAUUSD")                                        # switch off
    _run_bars(eng, RUN_UP)
    assert not [z for z in eng.zones() if z.zone_type == VSS3_TYPE_B]


def test_type_b_minimum_distance_is_a_setting():
    eng = _engine("XAUUSD", vss3_type_b_zones=True, vss3_type_b_min_dist_pct=0.10)
    _run_bars(eng, NEAR)                                           # 0.137 % beyond: below 0.15, above 0.10
    assert len([z for z in eng.zones() if z.zone_type == VSS3_TYPE_B]) == 1


def test_type_b_sell_mirror():
    down = [(o * -1 + 200, l * -1 + 200, h * -1 + 200, c * -1 + 200) for o, h, l, c in RUN_UP]
    eng = _engine("XAUUSD", vss3_type_b_zones=True)
    _run_bars(eng, down)
    b = [z for z in eng.zones() if z.zone_type == VSS3_TYPE_B]
    assert len(b) == 1 and b[0].side == "SUPPLY"
    top = 200 - 99.55
    assert abs(b[0].zone_top - top) < 1e-9 and abs(b[0].zone_bottom - (top - top * 0.00033)) < 1e-9
    assert b[0].entry1 == b[0].zone_bottom and abs(b[0].sl_price - (top + 2.0)) < 1e-9


# ------------------------------------------------------------------ e) flips

def _flip_engine(**extra) -> tuple[LebPrimeEngine, ZoneRecord]:
    eng = _engine("XAUUSD", vss3_far_edge_sl=True, **extra)
    zone = ZoneRecord(engine_zone_id="XAU-5M-B-0102-LEB01", side="DEMAND", source_bar_index=-20, source_time="t", zone_top=100.0, zone_bottom=99.0,
                      created_bar_index=0, created_time="2025-01-02T00:00:00+00:00", symbol="XAUUSD", timeframe="M5",
                      limit_created_bar_index=0, limit_created_time="2025-01-02T00:00:00+00:00", entry1=100.0, entry2=99.0,
                      entry_price=100.0, sl_price=97.0, tp1_price=103.0, tp2_price=106.0, tp_price=106.0, metadata={"pine_state": "SL_HIT"})
    eng._zones = [zone]
    eng._bars = [Candle(0, "2025-01-02T00:00:00+00:00", 101.0, 101.5, 100.5, 101.0)]
    return eng, zone


def _feed(eng: LebPrimeEngine, bars: list[tuple]) -> None:
    for (o, h, l, c) in bars:
        i = len(eng._bars)
        bar = Candle(i, (pd.Timestamp("2025-01-02T00:00:00+00:00") + pd.Timedelta(minutes=5 * i)).isoformat(), o, h, l, c)
        eng._bars.append(bar)
        eng._manage_zones(bar)


def test_flip_after_the_first_stop_places_the_opposite_limit_at_the_far_edge():
    eng, zone = _flip_engine(vss3_flips=True)
    _feed(eng, [(101.0, 101.0, 99.9, 100.2),     # fill at 100
                (99.95, 99.95, 96.5, 96.8),      # stop 97 touched -> SL_HIT (the candle's high is still inside the zone)
                (96.8, 97.5, 96.0, 97.0)])       # completely below 99, closes 2 % under -> flip
    assert zone.terminal_state == "SL_HIT"
    flips = [z for z in eng.zones() if z.zone_type == VSS3_FLIP]
    assert len(flips) == 1
    f = flips[0]
    assert f.side == "SUPPLY" and (f.zone_top, f.zone_bottom) == (100.0, 99.0)
    assert f.entry1 == 99.0 and f.sl_price == 102.0 and f.limit_created_bar_index == 3 and f.parent_zone_id == zone.engine_zone_id
    # the flip trades like any LIMIT: a later touch of 99 fills it
    _feed(eng, [(97.0, 99.2, 96.9, 98.0)])
    assert f.activated_bar_index == 4


def test_flip_needs_a_full_candle_beyond_and_is_cancelled_by_a_body_back_above():
    eng, zone = _flip_engine(vss3_flips=True)
    _feed(eng, [(101.0, 101.0, 99.9, 100.2),
                (99.95, 99.95, 96.5, 99.5),      # stopped but closes back inside the zone: no flip yet
                (99.5, 100.8, 99.2, 100.6)])     # body back above the top: the watch ends
    _feed(eng, [(100.6, 100.6, 96.0, 96.5)])
    assert not [z for z in eng.zones() if z.zone_type == VSS3_FLIP]
    eng, zone = _flip_engine(vss3_flips=True)
    _feed(eng, [(101.0, 101.0, 99.9, 100.2),
                (99.95, 99.95, 96.5, 99.5),
                (98.97, 98.98, 98.85, 98.95)])   # completely below 99 but closes only 0.05 % under: not far enough
    assert not [z for z in eng.zones() if z.zone_type == VSS3_FLIP]
    _feed(eng, [(98.95, 98.98, 98.0, 98.2)])     # 0.81 % under: flips
    assert len([z for z in eng.zones() if z.zone_type == VSS3_FLIP]) == 1


def test_no_flip_when_off_after_a_trailing_exit_or_of_a_flip():
    eng, zone = _flip_engine()
    _feed(eng, [(101.0, 101.0, 99.9, 100.2), (99.95, 99.95, 96.5, 96.8), (96.8, 97.5, 96.0, 97.0)])
    assert not [z for z in eng.zones() if z.zone_type == VSS3_FLIP]
    eng, zone = _flip_engine(vss3_flips=True)
    zone.metadata["trail_stop"] = 101.0          # stop already trailed: a stop-out is a TRAIL/BE exit, not the first stop
    _feed(eng, [(101.0, 101.0, 99.9, 100.2), (99.95, 99.95, 96.5, 96.8), (96.8, 97.5, 96.0, 97.0)])
    assert zone.terminal_state != "SL_HIT" and not [z for z in eng.zones() if z.zone_type == VSS3_FLIP]
    eng, zone = _flip_engine(vss3_flips=True)
    zone.zone_type = VSS3_FLIP
    _feed(eng, [(101.0, 101.0, 99.9, 100.2), (99.95, 99.95, 96.5, 96.8), (96.8, 97.5, 96.0, 97.0)])
    assert zone.terminal_state == "SL_HIT" and len([z for z in eng.zones() if z.zone_type == VSS3_FLIP]) == 1   # only the original


def test_flip_uses_the_clamped_order_zone():
    eng, zone = _flip_engine(vss3_flips=True)
    zone.metadata.update({"vss3_order_top": 99.8, "vss3_order_bottom": 99.2})
    zone.entry1 = zone.entry_price = 99.8
    _feed(eng, [(101.0, 101.0, 99.7, 100.2), (99.75, 99.75, 96.5, 96.8), (96.8, 97.5, 96.0, 97.0)])
    f = [z for z in eng.zones() if z.zone_type == VSS3_FLIP][0]
    assert (f.zone_top, f.zone_bottom, f.entry1, f.sl_price) == (99.8, 99.2, 99.2, 101.8)


# ------------------------------------------------------------------ service: extra zones go to the broker like any LIMIT

def test_service_sends_a_type_b_limit_with_its_far_edge_stop(tmp_path):
    from tests.test_lebprime_live_v3_4_0 import _FakeConnector, _FakeRiskManager, _config

    config = _config(enabled=True, mode="LIVE")
    config["lebprime_v3_4_0"]["parameters"].update({**V1, **ALL_ON})
    connectors = {}
    service = LebPrimeLiveService(config, tmp_path / "live.db", connector_factory=lambda mapping: connectors.setdefault(mapping.logical_symbol, _FakeConnector(mapping)),
                                  risk_manager=_FakeRiskManager(), risk_state={})
    assert service.start()[0]
    context = service.contexts["XAUUSD-M5"]
    service.process_frame(context.key, pd.DataFrame({"time": [], "open": [], "high": [], "low": [], "close": []}))
    context.bootstrapped = True
    t0 = pd.Timestamp("2026-09-17T08:00:00+00:00")
    flat = [(100.0, 100.3, 99.7, 100.1) if i % 2 else (100.1, 100.4, 99.8, 100.0) for i in range(30)]
    for i, (o, h, l, c) in enumerate(flat + RUN_UP):
        service.process_closed_candle(context.key, Candle(i, (t0 + pd.Timedelta(minutes=5 * i)).isoformat(), o, h, l, c))
    sent = connectors["XAUUSD"].sent
    assert len(sent) == 1
    assert abs(sent[0]["price"] - 99.55 * 1.00033) < 0.01 and abs(sent[0]["sl"] - 97.55) < 0.01 and sent[0]["tp"] == 0.0


# ------------------------------------------------------------------ type A zones, close stop, LebPrime zones off, H1

def test_type_a_zones_match_the_replica_prints():
    """Type A LIMITs (time, side, near edge, far edge) equal the replica's prints (vss3match nsim._run, A settings)."""
    import json
    from pathlib import Path

    from services.indicator_lab.lebprime_engine import VSS3_TYPE_A

    ref = json.loads((Path(__file__).parent / "data" / "vss3_type_a_replica.json").read_text())
    for name, sym, tf, walk in (("gold_m30", "XAUUSD", "M30", (4000, 5, 2000.0, 2.0, 1.5, "30min")), ("us30_h1", "US30", "H1", (3000, 9, 40000.0, 25.0, 15.0, "60min"))):
        eng = LebPrimeEngine({**default_parameters("LEBPRIME"), **V1, "vss3_type_a_zones": True, "vss3_lebprime_zones": False}, symbol=sym, timeframe=tf)
        eng.run(_walk(*walk))
        got = sorted([z.limit_created_time, z.side, round(z.entry1, 6), round(z.entry2, 6)] for z in eng.zones()
                     if z.zone_type == VSS3_TYPE_A and z.limit_created_time >= ref["_cutoff"][name])
        assert len(got) == len(ref[name]) > 30
        assert got == ref[name]
        assert not [z for z in eng.zones() if z.zone_type not in (VSS3_TYPE_A, VSS3_FLIP, VSS3_TYPE_B)]   # LebPrime zones off


def test_type_a_stop_is_beyond_the_far_edge():
    from services.indicator_lab.lebprime_engine import VSS3_TYPE_A

    eng = LebPrimeEngine({**default_parameters("LEBPRIME"), **V1, "vss3_type_a_zones": True}, symbol="XAUUSD", timeframe="M30")
    eng.run(_walk(1500, 5, 2000.0, 2.0, 1.5, "30min"))
    zones = [z for z in eng.zones() if z.zone_type == VSS3_TYPE_A]
    assert zones
    for z in zones:
        assert abs(z.sl_price - (z.zone_bottom - 2.0 if z.side == "DEMAND" else z.zone_top + 2.0)) < 1e-9


def _close_stop_engine(**extra) -> tuple[LebPrimeEngine, ZoneRecord]:
    return _flip_engine(vss3_close_stop=True, **extra)


def test_close_stop_ignores_a_wick_and_exits_at_the_close_beyond_the_stop():
    eng, zone = _close_stop_engine()
    assert eng.hard_stop_price(zone) == 97.0 - 3.0                       # 1R emergency broker stop beyond the SL
    _feed(eng, [(101.0, 101.0, 99.9, 100.2),     # fill at 100
                (99.9, 100.0, 96.5, 99.5),       # wick through the 97 stop, closes above: still open
                (99.5, 99.6, 96.9, 97.6),        # closes above the stop
                (97.6, 97.7, 96.6, 96.8),        # closes below, but less than half the body (97.6 -> 96.8) is below 97
                (97.4, 97.5, 96.0, 96.2)])       # body 97.4 -> 96.2, two thirds below 97: exit at the close
    assert zone.terminal_state == "SL_HIT" and zone.exit_price == 96.2


def test_close_stop_emergency_stop_and_the_moved_trail_are_touch_stops():
    eng, zone = _close_stop_engine()
    _feed(eng, [(101.0, 101.0, 99.9, 100.2), (99.9, 100.0, 93.9, 99.0)])   # 94 emergency stop touched
    assert zone.terminal_state == "SL_HIT" and zone.exit_price == 94.0
    eng, zone = _close_stop_engine()
    eng._atr = lambda length: 1.0
    _feed(eng, [(101.0, 101.0, 99.9, 100.2), (100.2, 104.5, 100.1, 104.0)])  # +1R reached -> trail to 103.5
    assert zone.metadata["trail_stop"] == 103.5 and zone.terminal_state is None
    _feed(eng, [(104.0, 104.2, 103.4, 103.9)])                                  # touch of the moved stop
    assert zone.terminal_state == "TRAIL_EXIT" and zone.exit_price == 103.5


def test_close_stop_off_keeps_the_touch_stop():
    eng, zone = _flip_engine()
    assert eng.hard_stop_price(zone) is None
    _feed(eng, [(101.0, 101.0, 99.9, 100.2), (99.9, 100.0, 96.5, 99.5)])
    assert zone.terminal_state == "SL_HIT" and zone.exit_price == 97.0


def test_h1_is_a_v1_timeframe():
    from services.lebprime_live.service import LebPrimeLiveService as S
    from services.lebprime_live.timeframes import normalize_lebprime_timeframe

    assert normalize_lebprime_timeframe("H1") == "H1"
    assert S._timeframe_minutes("H1") == 60 and S._timeframe_minutes("M45") == 45


def test_profit_config_snippet_loads(tmp_path):
    import json
    from pathlib import Path

    snippet = json.loads((Path(__file__).resolve().parents[1] / "deploy" / "lebprime_v3_4_0.vss3_gold.json").read_text())
    block = snippet["lebprime_v3_4_0"]
    assert block["symbols"] == ["XAUUSD"] and block["timeframes"] == ["M30", "M45", "H1"]
    base = {"lebprime_v3_4_0": {**block, "enabled": False, "execution_mode": "DRY", "rollover_guard": {"enabled": False}}}
    service = LebPrimeLiveService(base, tmp_path / "c.db", connector_factory=lambda mapping: None, risk_state={})
    assert sorted(service.contexts) == ["XAUUSD-H1", "XAUUSD-M30", "XAUUSD-M45"]
    p = service.contexts["XAUUSD-H1"].engine.parameters
    assert p["vss3_type_a_zones"] and p["vss3_type_b_zones"] and p["vss3_flips"] and p["vss3_close_stop"] and not p["vss3_lebprime_zones"]
    assert p["vss3_trend_filter"]


def _trend_engine(prices: list[float], tf: str = "H1", minutes: int = 60, **extra) -> LebPrimeEngine:
    eng = _engine("XAUUSD", vss3_trend_filter=True, **extra)
    eng.timeframe = tf
    t0 = pd.Timestamp("2025-01-01T00:00:00+00:00")
    eng._bars = [Candle(i, (t0 + pd.Timedelta(minutes=minutes * i)).isoformat(), p, p + 0.5, p - 0.5, p) for i, p in enumerate(prices)]
    return eng


def test_trend_filter_buys_only_above_and_sells_only_below_the_h4_ema200():
    up = _trend_engine([1000.0 + i for i in range(900)])            # 225 H4 candles, rising
    assert up._vss3_trend_ok(True) and not up._vss3_trend_ok(False)
    down = _trend_engine([3000.0 - i for i in range(900)])
    assert down._vss3_trend_ok(False) and not down._vss3_trend_ok(True)
    short = _trend_engine([1000.0 + i for i in range(700)])         # 175 H4 candles: EMA200 not ready -> nothing allowed
    assert not short._vss3_trend_ok(True) and not short._vss3_trend_ok(False)
    off = _engine("XAUUSD")
    assert off._vss3_trend_ok(True) and off._vss3_trend_ok(False)


def test_trend_filter_uses_closed_h4_candles_only():
    eng = _trend_engine([1000.0 + i for i in range(800)])           # exactly 200 H4 candles
    assert eng._vss3_trend_ok(True)
    assert eng._vss3_h4["n"] == 200
    t0 = pd.Timestamp("2025-01-01T00:00:00+00:00")
    for i in range(800, 803):                                        # 3 of the 4 H1 candles of the next H4: not closed yet
        eng._bars.append(Candle(i, (t0 + pd.Timedelta(hours=i)).isoformat(), 0.0, 1.0, 0.0, 0.5))
        eng._vss3_trend_ok(True)
        assert eng._vss3_h4["n"] == 200
    eng._bars.append(Candle(803, (t0 + pd.Timedelta(hours=803)).isoformat(), 0.0, 1.0, 0.0, 0.5))
    eng._vss3_trend_ok(True)
    assert eng._vss3_h4["n"] == 201


def test_trend_filter_blocks_the_counter_trend_vss3_order():
    eng = _trend_engine([1000.0 + i for i in range(900)])
    bar = eng._bars[-1]
    assert eng._vss3_extra_zone(False, 1900.0, 1899.0, bar, zone_type=VSS3_TYPE_B, zone_id="x-sell", source=bar, entry=1899.0, atr=1.0, metadata={}) is None
    z = eng._vss3_extra_zone(True, 1890.0, 1889.0, bar, zone_type=VSS3_TYPE_B, zone_id="x-buy", source=bar, entry=1890.0, atr=1.0, metadata={})
    assert z is not None and z.side == "DEMAND"


# ------------------------------------------------------------------ trend filter from real H4 candles (MT5)

def _h4(n: int, start: float, step: float, first_close: str = "2025-01-01T04:00:00+00:00") -> tuple[list[int], list[float]]:
    t0 = int(pd.Timestamp(first_close).timestamp())
    return [t0 + 14400 * i for i in range(n)], [start + step * i for i in range(n)]


def test_h4_bars_set_the_trend_on_any_timeframe():
    eng = _trend_engine([3000.0 - i * 0.01 for i in range(50)], tf="M1", minutes=1)   # 50 M1 candles: no H4 of its own
    assert not eng._vss3_trend_ok(True) and not eng._vss3_trend_ok(False)
    times, closes = _h4(300, 1000.0, 1.0, first_close="2024-11-01T04:00:00+00:00")   # rising H4, all closed before the M1 candles
    eng.set_h4_bars(times, closes)
    assert eng._vss3_trend_ok(True) and not eng._vss3_trend_ok(False)                 # H4 decides, not the falling M1 candles


def test_h4_bars_use_only_h4_candles_closed_by_the_candle_close():
    # H4 closes every 4 h from 2025-01-01 04:00; the 200th (EMA200 ready) closes 2025-02-03 04:00
    times, closes = _h4(400, 1000.0, 1.0)
    ready = pd.Timestamp(times[199], unit="s", tz="UTC")
    eng = _engine("XAUUSD", vss3_trend_filter=True)
    eng.timeframe = "M5"
    eng.set_h4_bars(times, closes)
    before = ready - pd.Timedelta(minutes=10)                                         # this M5 candle closes 03:55
    eng._bars = [Candle(0, before.isoformat(), 1.0, 1.0, 1.0, 1.0)]
    assert eng._vss3_trend_from_h4_bars(True) is None                                 # 199 H4 closed: not ready, fall back
    eng._bars = [Candle(0, (ready - pd.Timedelta(minutes=5)).isoformat(), 1.0, 1.0, 1.0, 1.0)]   # closes exactly 04:00
    assert eng._vss3_trend_from_h4_bars(True) is True


def test_service_feeds_closed_h4_bars_and_falls_back_on_failure(tmp_path):
    class H4Connector:
        def __init__(self, fail: bool = False):
            self.fail, self.calls = fail, 0

        def fetch_rates(self, timeframe, bars, min_rows=1):
            self.calls += 1
            assert timeframe == "H4"
            if self.fail:
                raise RuntimeError("gateway down")
            opens = pd.date_range("2026-09-01T00:00:00+00:00", periods=500, freq="4h")
            return pd.DataFrame({"time": opens, "open": 1.0, "high": 1.0, "low": 1.0, "close": [1000.0 + i for i in range(500)]})

    base = {"lebprime_v3_4_0": {"enabled": False, "execution_mode": "DRY", "symbols": ["XAUUSD"], "timeframes": ["M5"],
                                "parameters": {"gold_buffer": 1.0, "vss3_trend_filter": True}, "rollover_guard": {"enabled": False}}}
    service = LebPrimeLiveService(base, tmp_path / "h4.db", connector_factory=lambda mapping: None, risk_state={})
    context = service.contexts["XAUUSD-M5"]
    now = pd.Timestamp("2026-11-23T10:30:00+00:00").to_pydatetime()       # the H4 opened 08:00 is still forming
    service.connectors["XAUUSD"] = H4Connector()
    service._refresh_h4_trend(context, now)
    ext = context.engine._vss3_h4_ext
    assert ext["t"][-1] == int(pd.Timestamp("2026-11-23T08:00:00+00:00").timestamp())   # last closed H4 = 04:00-08:00
    service._refresh_h4_trend(context, now)
    assert service.connectors["XAUUSD"].calls == 1                         # cached until the next H4 can close
    service2 = LebPrimeLiveService(base, tmp_path / "h4b.db", connector_factory=lambda mapping: None, risk_state={})
    service2.connectors["XAUUSD"] = H4Connector(fail=True)
    service2._refresh_h4_trend(service2.contexts["XAUUSD-M5"], now)
    assert service2.contexts["XAUUSD-M5"].engine.__dict__.get("_vss3_h4_ext") is None
