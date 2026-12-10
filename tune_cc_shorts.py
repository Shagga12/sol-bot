"""Train-only filter sweep for Capital Connect short candidates.

This is research code only. It does not change the production bot or place orders.
The held-out test segment is evaluated once using parameters selected on training data.
"""
import itertools
import json
from datetime import datetime, timezone

import backtest_cc_strategy as bt
from cc_strategy import evaluate_closed_candles as base_signal, MIN_CANDLES

CANDIDATES = {
    "ETHUSDT": {
        "rsi_max": [42.0, 44.0, 46.0],
        "relative_volume_min": [1.05, 1.15, 1.25],
        "atr_pct_min": [0.10, 0.15],
        "atr_pct_max": [2.5],
    },
    "BNBUSDT": {
        "rsi_max": [42.0, 44.0, 46.0],
        "relative_volume_min": [1.05, 1.15, 1.25],
        "atr_pct_min": [0.10, 0.15],
        "atr_pct_max": [2.5],
    },
}


def filtered_signal(candles, cfg):
    signal = base_signal(candles)
    if signal.get("direction") != -1:
        return signal
    values = signal.get("metrics") or {}
    if (values.get("rsi", 100) > cfg["rsi_max"]
            or values.get("relative_volume", 0) < cfg["relative_volume_min"]
            or values.get("atr_pct", 0) < cfg["atr_pct_min"]
            or values.get("atr_pct", 999) > cfg["atr_pct_max"]):
        return {"direction": 0, "reason": "short_tuning_filter", "metrics": values}
    return signal


def main():
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "selection": "highest training net P&L among candidates with at least 20 closed trades; test never used for selection",
        "warning": "Small sample and regime dependence remain possible; no candidate is approved for live trading.",
        "pairs": {},
    }
    original = bt.evaluate_closed_candles
    try:
        for symbol, grid in CANDIDATES.items():
            candles = bt.fetch_candles(symbol, bt.DAYS)
            split = int(len(candles) * bt.TRAIN_FRACTION)
            keys = list(grid)
            configs = [
                dict(zip(keys, values))
                for values in itertools.product(*(grid[key] for key in keys))
            ]
            trials = []
            for cfg in configs:
                bt.evaluate_closed_candles = lambda rows, c=cfg: filtered_signal(rows, c)
                trades, open_at_end = bt.evaluate_period(
                    candles, MIN_CANDLES, split, symbol, side_filter="short"
                )
                stats = bt.metrics(trades)
                trials.append({
                    "config": cfg, "train": stats,
                    "open_at_train_end_excluded": open_at_end,
                })
            eligible = [row for row in trials if row["train"]["trades"] >= 20]
            pool = eligible or trials
            best = max(pool, key=lambda row: (
                row["train"]["net_pnl_usdt"],
                row["train"]["profit_factor"] if isinstance(row["train"]["profit_factor"], (int, float)) else 0,
            ))
            bt.evaluate_closed_candles = lambda rows, c=best["config"]: filtered_signal(rows, c)
            test_trades, test_open = bt.evaluate_period(
                candles, split, len(candles) - 1, symbol, side_filter="short"
            )
            report["pairs"][symbol] = {
                "candidate_count": len(trials),
                "eligible_training_candidates": len(eligible),
                "selected": best,
                "held_out_test": bt.metrics(test_trades),
                "open_at_test_end_excluded": test_open,
                "test_exit_reasons": {
                    reason: bt.metrics([t for t in test_trades if t["reason"] == reason])
                    for reason in sorted({t["reason"] for t in test_trades})
                },
            }
    finally:
        bt.evaluate_closed_candles = original

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
