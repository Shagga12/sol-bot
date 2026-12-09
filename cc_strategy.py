"""Closed-candle, Freqtrade-inspired entry filters for Capital Connect.

Input candles must be completed OHLCV candles in chronological order.
This module is dependency-free so the live bot and tests use identical calculations.
"""
from math import isfinite

MIN_CANDLES = 60


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _rsi(values, period=14):
    if len(values) <= period:
        return None
    changes = [b - a for a, b in zip(values, values[1:])]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((period - 1) * avg_gain + gain) / period
        avg_loss = ((period - 1) * avg_loss + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    relative_strength = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + relative_strength)


def _atr(candles, period=14):
    if len(candles) <= period:
        return None
    true_ranges = []
    previous_close = candles[0]["close"]
    for candle in candles[1:]:
        high, low = candle["high"], candle["low"]
        true_ranges.append(max(high - low, abs(high - previous_close),
                               abs(low - previous_close)))
        previous_close = candle["close"]
    value = sum(true_ranges[:period]) / period
    for true_range in true_ranges[period:]:
        value = ((period - 1) * value + true_range) / period
    return value


def evaluate_closed_candles(candles):
    """Return long/short only when trend, momentum, volume and volatility agree."""
    if len(candles) < MIN_CANDLES:
        return {"direction": 0, "reason": "warming_up", "required": MIN_CANDLES}

    normalized = []
    for candle in candles:
        try:
            row = {key: float(candle[key])
                   for key in ("high", "low", "close", "volume")}
        except (KeyError, TypeError, ValueError):
            return {"direction": 0, "reason": "invalid_candle"}
        if (not all(isfinite(value) for value in row.values())
                or row["low"] <= 0 or row["volume"] < 0
                or row["high"] < max(row["low"], row["close"])
                or row["low"] > min(row["high"], row["close"])):
            return {"direction": 0, "reason": "invalid_candle"}
        normalized.append(row)

    closes = [row["close"] for row in normalized]
    volumes = [row["volume"] for row in normalized]
    ema_fast = _ema(closes, 9)
    ema_mid = _ema(closes, 21)
    ema_slow = _ema(closes, 50)
    ema_mid_prior = _ema(closes[:-5], 21)
    rsi = _rsi(closes, 14)
    atr = _atr(normalized, 14)
    last_close = closes[-1]
    average_volume = sum(volumes[-21:-1]) / 20.0
    relative_volume = volumes[-1] / average_volume if average_volume > 0 else 0.0
    atr_pct = atr / last_close if atr is not None and last_close else 0.0
    ema_mid_slope_pct = ((ema_mid / ema_mid_prior - 1.0) * 100.0
                         if ema_mid is not None and ema_mid_prior else 0.0)
    extension_atr = abs(last_close - ema_fast) / atr if atr and ema_fast is not None else 0.0

    metrics = {
        "ema_fast": ema_fast, "ema_mid": ema_mid, "ema_slow": ema_slow,
        "rsi": rsi, "atr_pct": atr_pct * 100.0,
        "relative_volume": relative_volume,
        "ema_mid_slope_pct": ema_mid_slope_pct,
        "extension_atr": extension_atr,
    }
    if not all(value is not None and isfinite(value)
               for value in metrics.values()):
        return {"direction": 0, "reason": "insufficient_indicator_data",
                "metrics": metrics}
    # Ignore very quiet markets and unusually volatile conditions.
    if not 0.0010 <= atr_pct <= 0.035:
        return {"direction": 0, "reason": "volatility_filter",
                "metrics": metrics}
    if relative_volume < 1.05:
        return {"direction": 0, "reason": "volume_filter", "metrics": metrics}
    # Require the medium trend to be strengthening, not merely stacked, and
    # avoid chasing entries that have already stretched far from the fast EMA.
    if extension_atr > 1.8:
        return {"direction": 0, "reason": "overextended_entry", "metrics": metrics}

    if (ema_fast > ema_mid > ema_slow and last_close > ema_fast
            and ema_mid_slope_pct >= 0.03 and 52.0 <= rsi <= 68.0):
        return {"direction": 1, "reason": "trend_momentum_volume_confirmed",
                "metrics": metrics}
    if (ema_fast < ema_mid < ema_slow and last_close < ema_fast
            and ema_mid_slope_pct <= -0.03 and 32.0 <= rsi <= 48.0):
        return {"direction": -1, "reason": "trend_momentum_volume_confirmed",
                "metrics": metrics}
    return {"direction": 0, "reason": "no_confluence", "metrics": metrics}
