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
    ema_regime = _ema(closes, 200)
    ema_regime_prior = _ema(closes[:-24], 200) if len(closes) > 224 else None
    rsi = _rsi(closes, 14)
    atr = _atr(normalized, 14)
    last_close = closes[-1]
    average_volume = sum(volumes[-21:-1]) / 20.0
    relative_volume = volumes[-1] / average_volume if average_volume > 0 else 0.0
    atr_pct = atr / last_close if atr is not None and last_close else 0.0

    metrics = {
        "ema_fast": ema_fast, "ema_mid": ema_mid, "ema_slow": ema_slow,
        "ema_regime": ema_regime, "rsi": rsi, "atr_pct": atr_pct * 100.0,
        "relative_volume": relative_volume,
    }
    required_metrics = (ema_fast, ema_mid, ema_slow, rsi, atr_pct, relative_volume)
    if not all(value is not None and isfinite(value)
               for value in required_metrics):
        return {"direction": 0, "reason": "insufficient_indicator_data",
                "metrics": metrics}
    # Ignore very quiet markets and unusually volatile conditions.
    if not 0.0010 <= atr_pct <= 0.035:
        return {"direction": 0, "reason": "volatility_filter",
                "metrics": metrics}
    if relative_volume < 1.05:
        return {"direction": 0, "reason": "volume_filter", "metrics": metrics}

    # Longs use a stricter bullish regime and a pullback/reclaim entry.
    # The 200-EMA regime gate intentionally keeps longs out of bearish markets.
    pullback_seen = False
    if ema_regime is not None:
        for index in range(max(20, len(normalized) - 7), len(normalized) - 1):
            prior_ema21 = _ema(closes[:index + 1], 21)
            prior_low = normalized[index]["low"]
            if prior_ema21 and prior_ema21 * 0.988 <= prior_low <= prior_ema21 * 1.004:
                pullback_seen = True
                break
    previous_ema9 = _ema(closes[:-1], 9)
    previous_close = closes[-2]
    bullish_regime = (
        ema_regime is not None and ema_regime_prior is not None
        and ema_slow > ema_regime and ema_regime > ema_regime_prior
    )
    long_reclaim = (
        bullish_regime and ema_fast > ema_mid > ema_slow
        and previous_close <= previous_ema9 and last_close > ema_fast
        and 50.0 <= rsi <= 64.0 and pullback_seen
    )
    metrics["bullish_regime"] = bullish_regime
    metrics["pullback_seen"] = pullback_seen
    metrics["long_reclaim"] = long_reclaim
    if long_reclaim:
        return {"direction": 1, "reason": "bullish_regime_pullback_reclaim",
                "metrics": metrics}
    # Keep the existing short trigger unchanged.
    if (ema_fast < ema_mid < ema_slow and last_close < ema_fast
            and 32.0 <= rsi <= 48.0):
        return {"direction": -1, "reason": "trend_momentum_volume_confirmed",
                "metrics": metrics}
    return {"direction": 0, "reason": "no_confluence", "metrics": metrics}
