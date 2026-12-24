"""Minimum-lot round-up limit is configurable (lebprime_v3_4_0.min_lot_max_risk_pct, default 2%)."""
from types import SimpleNamespace

from tests.test_lebprime_live_v3_4_0 import _zone
from tests.test_lebprime_risk_cap import _live

SIZING = {"valid": False, "reason_code": "volume_below_min", "min_volume": 0.1, "raw_lot": 0.05}
PLAN = {"sl_distance_pips": 10.0}          # 0.1 lot x 10 pips x 1 per pip = 1.0 at risk
SPEC = {"pip_value_per_lot": 1.0}
ACCOUNT = SimpleNamespace(balance=100.0)   # 1.0 = 1% of the balance


def _round(service):
    context = service.contexts["XAUUSD-M1"]
    zone = _zone("XAU-1M-S-1224-ML", "SUPPLY", "XAUUSD", "M1", 120, 122)
    return service._round_up_to_min_lot(context, zone, 1, dict(SIZING), PLAN, SPEC, ACCOUNT)


def test_default_allows_up_to_two_percent(tmp_path):
    service, _ = _live(tmp_path, {"enabled": False, "price_area_enabled": False})
    out = _round(service)
    assert out["valid"] and out["volume"] == 0.1


def test_lower_limit_refuses_the_minimum_lot(tmp_path):
    service, _ = _live(tmp_path, {"enabled": False, "price_area_enabled": False})
    service.config["lebprime_v3_4_0"]["min_lot_max_risk_pct"] = 0.5
    out = _round(service)
    assert not out["valid"] and out["reason_code"] == "volume_below_min_risk_too_high"
