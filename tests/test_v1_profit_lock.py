"""V1 profit lock: once a position has been +0.5R in profit, the broker SL keeps 70% of the best profit seen.

Christian's rule (8 Dec 2026): a trade that was in profit must never close at a loss and must not give back most
of its peak. Checked every ~1.5 s with the stop manager, from the broker fill, independent of the candle-close trail.
DEMAND zone 100-102: fill 102, SL 99, risk 3. SUPPLY zone 100-102: fill 100, SL 103, risk 3.
"""

from __future__ import annotations

from types import SimpleNamespace

from tests.test_lebprime_fast_polling import _stop_setup


def _setup(tmp_path, *, side="DEMAND", bid=102.5, **lock):
    service, context, zone, connector = _stop_setup(tmp_path, side=side, bid=bid, profit_lock=True)
    # the 13 Dec rule (keep 70% of the peak from +0.5R) unless a test sets its own
    service.config["lebprime_v3_4_0"]["profit_lock"] = {"enabled": True, "trigger_r": 0.5, "keep_fraction": 0.7, "floor_r": 0.0, **lock}
    connector.positions[0].price_open = zone.entry1
    return service, zone, connector


def _price(service, connector, bid):
    connector.tick = SimpleNamespace(bid=bid, ask=round(bid + 0.2, 2))
    return service.manage_stops(force=True)


def test_no_lock_below_half_r(tmp_path):
    service, zone, connector = _setup(tmp_path)
    _price(service, connector, 103.4)          # +0.47R
    assert connector.modified == [] and connector.closed == []


def test_lock_keeps_70_percent_of_the_peak_and_only_tightens(tmp_path):
    service, zone, connector = _setup(tmp_path)
    actions = _price(service, connector, 104.0)    # peak +0.667R -> lock 0.467R = 103.40
    assert [a["action"] for a in actions] == ["move_stop"]
    assert connector.modified == [("3001", 103.4, "LP340-LOCK")]
    _price(service, connector, 105.5)              # peak +1.167R -> 104.45
    assert connector.modified[-1] == ("3001", 104.45, "LP340-LOCK")
    _price(service, connector, 104.6)              # pull-back: never loosened
    assert len(connector.modified) == 2 and connector.positions[0].sl == 104.45


def test_tiny_improvements_are_not_resent(tmp_path):
    service, zone, connector = _setup(tmp_path)
    _price(service, connector, 104.0)
    _price(service, connector, 104.05)             # +0.035R more lock < min step 0.05R
    assert len(connector.modified) == 1


def test_sell_lock(tmp_path):
    service, zone, connector = _setup(tmp_path, side="SUPPLY", bid=99.8)
    _price(service, connector, 97.8)               # ask 98.0: peak +0.667R -> lock 100 - 1.40 = 98.60
    assert connector.modified == [("3001", 98.6, "LP340-LOCK")]


def test_price_through_a_lock_that_could_not_be_sent_closes_at_market(tmp_path):
    service, zone, connector = _setup(tmp_path)
    connector.fail_modify = True
    _price(service, connector, 104.0)              # lock 103.40 rejected -> watched by the stop manager
    assert service._pending_stops["3001"]["comment"] == "LP340-LOCK"
    connector.fail_modify = False
    _price(service, connector, 103.3)              # bid below the lock: close, do not wait for the 1R stop
    assert connector.closed == [("3001", "LP340-LOCK")]


def test_lock_can_be_switched_off_and_tuned(tmp_path):
    service, zone, connector = _setup(tmp_path, enabled=False)
    _price(service, connector, 105.0)
    assert connector.modified == []
    service.config["lebprime_v3_4_0"]["profit_lock"] = {"enabled": True, "trigger_r": 1.0, "keep_fraction": 0.5, "floor_r": 0.0}
    _price(service, connector, 104.5)              # +0.83R < 1R trigger (peak 1.0R seen while off is not kept)
    assert connector.modified == []
    _price(service, connector, 105.3)              # +1.1R -> lock 0.55R = 103.65
    assert connector.modified == [("3001", 103.65, "LP340-LOCK")]


def test_position_without_its_order_row_is_left_alone(tmp_path):
    service, zone, connector = _setup(tmp_path)
    connector.positions.append(SimpleNamespace(ticket=9999, identifier=9999, comment="manual", magic=234000, volume=0.1,
                                               type=0, price_open=100.0, sl=99.0))
    _price(service, connector, 104.0)
    assert [m[0] for m in connector.modified] == ["3001"]
    assert service._lock_state["9999"]["unmanaged"]


def test_closed_position_state_is_dropped(tmp_path):
    service, zone, connector = _setup(tmp_path)
    _price(service, connector, 104.0)
    connector.positions.clear()
    _price(service, connector, 104.0)
    assert service._lock_state == {}


def test_instant_break_even_at_plus_1r(tmp_path):
    # Christian, 23 Dec 2026: a trade in profit must not close red, and no candle close is awaited.
    service, zone, connector = _setup(tmp_path, trigger_r=1.0, keep_fraction=0.0, floor_r=0.1)
    _price(service, connector, 104.9)              # +0.97R: not yet
    assert connector.modified == []
    _price(service, connector, 105.0)              # +1.0R -> entry + 0.1R = 102.30
    assert connector.modified == [("3001", 102.3, "LP340-LOCK")]
    _price(service, connector, 107.0)              # higher peak: break-even only (keep_fraction 0), the trail does the rest
    assert len(connector.modified) == 1


def test_default_is_instant_break_even_at_1r(tmp_path):
    service, zone, connector = _setup(tmp_path)
    service.config["lebprime_v3_4_0"].pop("profit_lock")
    assert service._profit_lock_config() == {"enabled": True, "trigger_r": 1.0, "keep_fraction": 0.0, "min_step_r": 0.05, "floor_r": 0.1}
