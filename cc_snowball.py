"""Paper-only, profit-funded pyramiding for Capital Connect.

This module calculates scale-in proposals; it never places exchange orders.
A caller must separately enforce the existing stop-loss, take-profit and exposure
controls. Values are USDT notionals and weighted-average entry prices.
"""
from math import isfinite

DEFAULT_TRIGGER_LEVELS = (0.01, 0.02)
DEFAULT_PROFIT_REINVEST_FRACTION = 0.25
DEFAULT_MAX_ADD_FRACTION = 0.25
DEFAULT_MAX_TOTAL_MULTIPLE = 1.50


def _positive_finite(value, name):
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a finite positive number") from None
    if not isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return result


def net_unrealized_profit(position, price, fee_rate=0.0005,
                          slippage_rate=0.0002):
    """Estimate open-position P&L after round-trip fees and slippage."""
    entry = _positive_finite(position.get("entry"), "entry")
    price = _positive_finite(price, "price")
    notional = _positive_finite(position.get("notional"), "notional")
    direction = position.get("direction")
    if direction not in (-1, 1):
        raise ValueError("direction must be 1 (long) or -1 (short)")
    quantity = notional / entry
    gross = direction * quantity * (price - entry)
    costs = quantity * (fee_rate + slippage_rate) * (entry + price)
    return gross - costs


def plan_snowball_add(position, price, leverage, *,
                      trigger_levels=DEFAULT_TRIGGER_LEVELS,
                      profit_reinvest_fraction=DEFAULT_PROFIT_REINVEST_FRACTION,
                      max_add_fraction=DEFAULT_MAX_ADD_FRACTION,
                      max_total_multiple=DEFAULT_MAX_TOTAL_MULTIPLE,
                      fee_rate=0.0005, slippage_rate=0.0002):
    """Return one bounded add-on proposal, or None when conditions are unmet.

    Each add is funded only from a fraction of positive estimated net open P&L.
    The add-on is capped relative to the original notional and total exposure.
    Trigger levels are measured from the original anchor, not the moving average.
    """
    if not isinstance(position, dict):
        raise ValueError("position must be a dictionary")
    leverage = _positive_finite(leverage, "leverage")
    if leverage > 20:
        raise ValueError("leverage must not exceed 20x")
    anchor = _positive_finite(position.get("anchor_price", position.get("entry")),
                              "anchor_price")
    current_price = _positive_finite(price, "price")
    initial_notional = _positive_finite(
        position.get("initial_notional", position.get("notional")),
        "initial_notional")
    current_notional = _positive_finite(position.get("notional"), "notional")
    direction = position.get("direction")
    if direction not in (-1, 1):
        raise ValueError("direction must be 1 (long) or -1 (short)")
    adds = position.get("snowball_adds", 0)
    if not isinstance(adds, int) or adds < 0:
        raise ValueError("snowball_adds must be a non-negative integer")
    if adds >= len(trigger_levels):
        return None

    reinvest = float(profit_reinvest_fraction)
    add_cap = float(max_add_fraction)
    total_cap = float(max_total_multiple)
    if not all(isfinite(v) for v in (reinvest, add_cap, total_cap)):
        raise ValueError("sizing limits must be finite")
    if not 0 < reinvest <= 1 or not 0 < add_cap <= 1 or total_cap < 1:
        raise ValueError("invalid snowball sizing limits")

    level = float(trigger_levels[adds])
    if not isfinite(level) or level <= 0:
        raise ValueError("trigger levels must be finite and positive")
    favorable_move = direction * (current_price / anchor - 1.0)
    if favorable_move < level:
        return None

    net_profit = net_unrealized_profit(
        position, current_price, fee_rate=fee_rate,
        slippage_rate=slippage_rate)
    if net_profit <= 0:
        return None

    profit_funded_notional = net_profit * leverage * reinvest
    per_add_cap = initial_notional * add_cap
    remaining_total_cap = initial_notional * total_cap - current_notional
    add_notional = min(profit_funded_notional, per_add_cap, remaining_total_cap)
    if not isfinite(add_notional) or add_notional <= 0.01:
        return None

    return {
        "add_notional": round(add_notional, 8),
        "net_profit_before_add": round(net_profit, 8),
        "trigger_level": level,
        "favorable_move": round(favorable_move, 8),
        "add_number": adds + 1,
    }


def apply_snowball_add(position, price, proposal):
    """Return a new position with weighted-average entry and bounded exposure."""
    if not proposal or not isinstance(proposal, dict):
        raise ValueError("a valid snowball proposal is required")
    updated = dict(position)
    old_entry = _positive_finite(position.get("entry"), "entry")
    old_notional = _positive_finite(position.get("notional"), "notional")
    fill_price = _positive_finite(price, "price")
    add_notional = _positive_finite(proposal.get("add_notional"), "add_notional")
    old_quantity = old_notional / old_entry
    add_quantity = add_notional / fill_price
    total_quantity = old_quantity + add_quantity
    updated["entry"] = (old_quantity * old_entry + add_quantity * fill_price) / total_quantity
    updated["notional"] = old_notional + add_notional
    updated.setdefault("anchor_price", old_entry)
    updated.setdefault("initial_notional", old_notional)
    updated["snowball_adds"] = int(position.get("snowball_adds", 0)) + 1
    updated["last_snowball_add_level"] = proposal["trigger_level"]
    return updated
