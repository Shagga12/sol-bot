"""Capital Connect's Bybit-style USDT perpetual paper strategy.

This is an explicit indicator-based imitation, not Bybit's proprietary bot logic.
It consumes completed Bybit linear candles and never submits orders.
"""
from cc_strategy import evaluate_closed_candles


def evaluate_bybit_futures_signal(candles):
    """Use completed-candle trend, momentum, volume and volatility confirmation."""
    return evaluate_closed_candles(candles)
