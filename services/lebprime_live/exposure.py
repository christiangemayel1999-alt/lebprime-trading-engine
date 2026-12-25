"""Account exposure rules for LebPrime live orders: a total-risk cap and one order per price area.

Pure helpers (no MT5): the service collects the bot's open positions and pending orders from the broker,
turns each into an ``Exposure`` and asks these functions what to allow or cancel.

Risk of one exposure = money lost if its BROKER stop is hit:
    max(0, adverse distance from the entry / open price to the broker SL) x volume x value per price unit per lot.
The broker SL is what MT5 will actually enforce. With the VSS3 candle-close rule it is the emergency stop
(1R beyond the strategy SL), so this is the true worst case, not the planned 1R. A position whose stop has
been trailed past its open price risks 0 (its loss is locked out).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

DEFAULT_MAX_TOTAL_RISK_PCT = 15.0
DEFAULT_PRICE_AREA_R = 1.0


@dataclass(frozen=True)
class Exposure:
    symbol: str          # broker symbol
    side: str            # "BUY" / "SELL"
    kind: str            # "POSITION" / "PENDING"
    ticket: str
    price: float         # pending entry or position open price
    sl: float            # broker stop (0 = none)
    volume: float
    value_per_price: float  # account money per 1.0 price move per 1 lot
    risk: float          # money lost if the broker stop is hit
    comment: str = ""


def side_of(kind: str, mt5_type: int) -> str:
    """MT5 position type 0 buy / 1 sell; order types 2 buy limit, 3 sell limit, 4 buy stop, 5 sell stop, 6/7 stop-limit."""
    value = int(mt5_type)
    if kind == "POSITION":
        return "BUY" if value == 0 else "SELL"
    return "BUY" if value % 2 == 0 else "SELL"


def stop_risk(side: str, price: float, sl: float, volume: float, value_per_price: float) -> float:
    """Money lost if ``sl`` is hit from ``price`` (0 when there is no stop or the stop is on the winning side)."""
    if not sl or volume <= 0 or value_per_price <= 0:
        return 0.0
    distance = (price - sl) if side == "BUY" else (sl - price)
    return max(0.0, float(distance)) * float(volume) * float(value_per_price)


def value_per_price(spec: dict[str, Any]) -> float:
    """Money per 1.0 price move per lot from the MT5 symbol spec (tick value / tick size)."""
    tick_size = float(spec.get("trade_tick_size") or spec.get("point") or 0.0)
    tick_value = float(spec.get("trade_tick_value") or 0.0)
    return tick_value / tick_size if tick_size > 0 else 0.0


def make_exposure(symbol: str, kind: str, item: Any, spec: dict[str, Any]) -> Exposure:
    get = (lambda name, default=None: item.get(name, default)) if isinstance(item, dict) else (lambda name, default=None: getattr(item, name, default))
    side = side_of(kind, int(get("type", 0) or 0))
    price = float(get("price_open", 0.0) or 0.0)
    sl = float(get("sl", 0.0) or 0.0)
    volume = float((get("volume", None) if kind == "POSITION" else (get("volume_current", None) or get("volume_initial", None) or get("volume", None))) or 0.0)
    vpp = value_per_price(spec)
    return Exposure(symbol, side, kind, str(get("ticket", "") or ""), price, sl, volume, vpp, stop_risk(side, price, sl, volume, vpp), str(get("comment", "") or ""))


def total_risk(exposures: Iterable[Exposure]) -> float:
    return float(sum(item.risk for item in exposures))


def cap_amount(balance: float, max_total_risk_pct: float) -> float:
    return max(0.0, float(balance)) * max(0.0, float(max_total_risk_pct)) / 100.0


def cap_allows(exposures: Iterable[Exposure], new_risk: float, balance: float, max_total_risk_pct: float) -> tuple[bool, float, float]:
    """(allowed, risk after the new order, cap) - the new order fits when the total stays within the cap."""
    after = total_risk(exposures) + max(0.0, float(new_risk))
    cap = cap_amount(balance, max_total_risk_pct)
    return after <= cap + 1e-9, after, cap


def open_scope(exposures: Iterable[Exposure]) -> list[Exposure]:
    """Only open positions: resting orders do not use up the cap (scope "open")."""
    return [item for item in exposures if item.kind == "POSITION"]


def pending_over_open_cap(exposures: Iterable[Exposure], balance: float, max_total_risk_pct: float) -> list[Exposure]:
    """Pending orders that would take OPEN risk past the cap if they filled now (each judged alone against the
    open positions), so they must not stay at the broker. Open positions are never chosen."""
    items = list(exposures)
    cap = cap_amount(balance, max_total_risk_pct)
    open_risk = total_risk(open_scope(items))
    return [item for item in items if item.kind == "PENDING" and item.risk > 0 and open_risk + item.risk > cap + 1e-9]


def side_count_excess(exposures: Iterable[Exposure], max_per_side: int, distance: Callable[[Exposure], float]) -> list[Exposure]:
    """Pending orders beyond ``max_per_side`` orders + positions on one symbol and side, furthest from price first.

    Open positions always keep their slot; the pending orders closest to price keep the remaining slots."""
    if max_per_side <= 0:
        return []
    groups: dict[tuple[str, str], list[Exposure]] = {}
    for item in exposures:
        groups.setdefault((item.symbol, item.side), []).append(item)
    chosen: list[Exposure] = []
    for items in groups.values():
        positions = [item for item in items if item.kind == "POSITION"]
        pending = sorted((item for item in items if item.kind == "PENDING"), key=distance)
        keep = max(0, max_per_side - len(positions))
        chosen.extend(pending[keep:])
    return chosen


def side_count(exposures: Iterable[Exposure], symbol: str, side: str, ignore_comments: Iterable[str] = ()) -> int:
    ignored = set(ignore_comments)
    return sum(1 for item in exposures if item.symbol == symbol and item.side == side and item.comment not in ignored)


def pending_risk_excess(exposures: Iterable[Exposure], balance: float, max_pending_risk_pct: float, distance: Callable[[Exposure], float]) -> list[Exposure]:
    """Pending orders to cancel, furthest from price first, until the resting-order risk is within its ceiling."""
    if max_pending_risk_pct <= 0:
        return []
    pending = [item for item in exposures if item.kind == "PENDING" and item.risk > 0]
    cap = cap_amount(balance, max_pending_risk_pct)
    total = total_risk(pending)
    chosen: list[Exposure] = []
    for item in sorted(pending, key=distance, reverse=True):
        if total <= cap + 1e-9:
            break
        chosen.append(item)
        total -= item.risk
    return chosen


def distance_r(item: Exposure, mid: float | None) -> float:
    """How far a pending order rests from the current price, in its own broker-stop distances (comparable across
    symbols: 3.0 = price must travel three stop-widths to fill it). Unknown price or stop -> 0 (treated as near)."""
    if mid is None or not item.sl:
        return 0.0
    width = abs(item.price - item.sl)
    return abs(item.price - mid) / width if width > 0 else 0.0


def pending_make_room(exposures: Iterable[Exposure], new_risk: float, new_distance_r: float, balance: float, max_pending_risk_pct: float,
                      distance: Callable[[Exposure], float]) -> list[Exposure] | None:
    """Resting orders to cancel so a NEW order fits under the resting-risk ceiling, or None when it cannot fit.

    Only orders resting further from price than the new one (``distance``, in stop-widths) may give way, furthest
    first, so the book keeps the orders most likely to fill instead of freezing on stale far ones (the PR 29 freeze
    of 15 Dec 2026). Returns [] when the new order already fits."""
    pending = [item for item in exposures if item.kind == "PENDING" and item.risk > 0]
    cap = cap_amount(balance, max_pending_risk_pct)
    total = total_risk(pending)
    if total + new_risk <= cap + 1e-9:
        return []
    chosen: list[Exposure] = []
    for item in sorted((item for item in pending if distance(item) > new_distance_r + 1e-9), key=distance, reverse=True):
        chosen.append(item)
        total -= item.risk
        if total + new_risk <= cap + 1e-9:
            return chosen
    return None


def cap_cancellations(exposures: Iterable[Exposure], balance: float, max_total_risk_pct: float, distance: Callable[[Exposure], float]) -> list[Exposure]:
    """Pending orders to cancel, furthest from price first, until the total risk is back within the cap.

    Open positions are never chosen. Returns [] when the total is already within the cap."""
    items = list(exposures)
    cap = cap_amount(balance, max_total_risk_pct)
    total = total_risk(items)
    if total <= cap + 1e-9:
        return []
    chosen: list[Exposure] = []
    pending = sorted((item for item in items if item.kind == "PENDING" and item.risk > 0), key=distance, reverse=True)
    for item in pending:
        if total <= cap + 1e-9:
            break
        chosen.append(item)
        total -= item.risk
    return chosen


def price_area_conflict(symbol: str, side: str, entry: float, width: float, exposures: Iterable[Exposure], ignore_comments: Iterable[str] = (),
                        other_width: Callable[[Exposure], float] | None = None) -> Exposure | None:
    """The bot's pending order or open position on the same symbol and side whose entry is within ``width`` of
    ``entry`` (the nearest one), or None. Orders of the same zone (``ignore_comments``, e.g. its Entry 2) do not
    count. ``width`` <= 0 disables the rule. ``other_width`` (optional) gives each existing order its own area
    too; the larger of the two widths then applies (a small M1 zone cannot sit inside an H1 order's area)."""
    if width <= 0:
        return None
    ignored = set(ignore_comments)
    near = [item for item in exposures if item.symbol == symbol and item.side == side and item.comment not in ignored
            and abs(item.price - entry) <= max(width, other_width(item) if other_width else 0.0) + 1e-12]
    return min(near, key=lambda item: abs(item.price - entry)) if near else None
