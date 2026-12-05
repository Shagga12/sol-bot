"""ETH and BNB walk-forward validation for Capital Connect short filters.

For each chronological fold and symbol, select a filter using only prior
training candles, then evaluate on the immediately following unseen segment.
Research only; no exchange orders are placed.
"""
import itertools
import json
from datetime import datetime, timezone

import backtest_cc_strategy as bt
from cc_strategy import evaluate_closed_candles as base_signal, MIN_CANDLES

GRID = {
    "rsi_max": [40.0, 42.0, 44.0, 46.0],
    "relative_volume_min": [1.05, 1.15, 1.25],
    "atr_pct_min": [0.10, 0.15],
    "atr_pct_max": [2.5],
}
MIN_TRAIN_TRADES = 20
FOLDS = [(0.50, 0.65), (0.65, 0.80), (0.80, 0.95)]


def filtered_signal(candles, cfg):
    signal = base_signal(candles)
    if signal.get("direction") != -1:
        return signal
    m = signal.get("metrics") or {}
    if (m.get("rsi", 100) > cfg["rsi_max"]
            or m.get("relative_volume", 0) < cfg["relative_volume_min"]
            or m.get("atr_pct", 0) < cfg["atr_pct_min"]
            or m.get("atr_pct", 999) > cfg["atr_pct_max"]):
        return {"direction": 0, "reason": "walk_forward_filter", "metrics": m}
    return signal


def validate_symbol(symbol, configs):
    candles = bt.fetch_candles(symbol, bt.DAYS)
    results = {
        "symbol": symbol,
        "candles": len(candles),
        "method": "three chronological walk-forward folds; select on prior data only, then test next segment",
        "grid_size": len(configs),
        "folds": [],
        "funding": "excluded; must be added before any live consideration",
        "liquidation": "not simulated",
        "approval": "research only; no live deployment",
    }
    original = bt.evaluate_closed_candles
    try:
        for fold_no, (train_fraction, test_end_fraction) in enumerate(FOLDS, 1):
            train_end = int(len(candles) * train_fraction)
            test_end = int(len(candles) * test_end_fraction)
            candidates = []
            for cfg in configs:
                bt.evaluate_closed_candles = lambda rows, c=cfg: filtered_signal(rows, c)
                train, train_open = bt.evaluate_period(
                    candles, MIN_CANDLES, train_end, symbol, side_filter="short"
                )
                candidates.append({
                    "config": cfg,
                    "train": bt.metrics(train),
                    "open_at_train_end_excluded": train_open,
                })
            eligible = [x for x in candidates if x["train"]["trades"] >= MIN_TRAIN_TRADES]
            pool = eligible or candidates
            selected = max(pool, key=lambda x: (
                x["train"]["net_pnl_usdt"],
                x["train"]["profit_factor"] if isinstance(x["train"]["profit_factor"], (int, float)) else 0,
            ))
            bt.evaluate_closed_candles = lambda rows, c=selected["config"]: filtered_signal(rows, c)
            test, test_open = bt.evaluate_period(
                candles, train_end, test_end, symbol, side_filter="short"
            )
            results["folds"].append({
                "fold": fold_no,
                "training_range": [0, train_end],
                "test_range": [train_end, test_end],
                "eligible_candidates": len(eligible),
                "selected": selected,
                "unseen_test": bt.metrics(test),
                "open_at_test_end_excluded": test_open,
                "test_exit_reasons": {
                    reason: bt.metrics([t for t in test if t["reason"] == reason])
                    for reason in sorted({t["reason"] for t in test})
                },
            })
    finally:
        bt.evaluate_closed_candles = original
    return results


def main():
    configs = [
        dict(zip(GRID, values))
        for values in itertools.product(*(GRID[key] for key in GRID))
    ]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbols": {},
        "warning": "Small samples and regime dependence remain possible. Historical results do not guarantee future performance.",
    }
    for symbol in ("ETHUSDT", "BNBUSDT"):
        report["symbols"][symbol] = validate_symbol(symbol, configs)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
