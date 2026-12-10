"""Historical, candle-based backtest for Capital Connect's Bybit paper strategy.

Fetches public Bybit linear 5-minute candles. Signals use completed candles only;
entries occur at the next candle open. Ambiguous same-candle stop/target events
are resolved conservatively (stop first). This is research tooling, not execution.
"""
import argparse
import json
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from bybit_strategy import evaluate_bybit_futures_signal

BASE = "https://api.bybit.com"
FEE_RATE = 0.0005
SLIPPAGE_RATE = 0.0002
MARGIN = 10.0
DEFAULT_LEVERAGE = 3
STOP_PCT = 0.01
TARGET_PCT = 0.04
TRAIL_ACTIVATE_PCT = 0.01
TRAIL_GIVEBACK_PCT = 0.005
COOLDOWN_SECONDS = 1800
ENTRY_INTERVAL_SECONDS = 900
INTERVAL_MS = 300_000


def fetch_history(symbol, days=30, end_ms=None):
    end_ms = int(time.time() * 1000) if end_ms is None else int(end_ms)
    start_ms = end_ms - days * 24 * 60 * 60 * 1000
    cursor = end_ms
    by_start = {}
    while cursor > start_ms:
        params = urlencode({"category": "linear", "symbol": symbol,
                            "interval": "5", "limit": 1000, "end": cursor})
        req = Request(BASE + "/v5/market/kline?" + params,
                      headers={"User-Agent": "CapitalConnect-Backtest/1.0"})
        with urlopen(req, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if payload.get("retCode") != 0:
            raise RuntimeError("Bybit historical candle request failed")
        rows = payload.get("result", {}).get("list", [])
        if not rows:
            break
        oldest = None
        for row in rows:
            ts = int(row[0])
            oldest = ts if oldest is None else min(oldest, ts)
            if start_ms <= ts and ts + INTERVAL_MS <= end_ms:
                by_start[ts] = {"start": ts, "open": float(row[1]),
                                "high": float(row[2]), "low": float(row[3]),
                                "close": float(row[4]), "volume": float(row[5]),
                                "close_time": ts + INTERVAL_MS}
        if oldest is None or oldest <= start_ms:
            break
        cursor = oldest - 1
        time.sleep(0.12)
    candles = [by_start[k] for k in sorted(by_start)]
    if len(candles) < 100:
        raise RuntimeError(f"Insufficient history returned: {len(candles)} candles")
    return candles


def net_pnl(direction, entry, exit_price, notional):
    qty = notional / entry
    gross = direction * qty * (exit_price - entry)
    costs = qty * FEE_RATE * (entry + exit_price) + qty * SLIPPAGE_RATE * (entry + exit_price)
    return gross - costs, gross, costs


def check_exit(position, candle):
    """Evaluate stops using only the peak known before this candle began."""
    d, entry = position["direction"], position["entry"]
    stop = entry * (1 - d * STOP_PCT)
    if (candle["low"] <= stop if d == 1 else candle["high"] >= stop):
        return stop, "stop_loss", position["peak"]
    target = entry * (1 + d * TARGET_PCT)
    if (candle["high"] >= target if d == 1 else candle["low"] <= target):
        return target, "take_profit", position["peak"]
    peak = position["peak"]
    if peak >= TRAIL_ACTIVATE_PCT:
        trail_price = entry * (1 + d * (peak - TRAIL_GIVEBACK_PCT))
        if (candle["low"] <= trail_price if d == 1 else candle["high"] >= trail_price):
            return trail_price, "trailing_stop", peak
    favorable_extreme = candle["high"] if d == 1 else candle["low"]
    peak = max(peak, d * (favorable_extreme / entry - 1))
    return None, None, peak


def backtest(candles, leverage=DEFAULT_LEVERAGE):
    notional = MARGIN * leverage
    trades = []
    position = None
    next_entry_at = 0
    last_entry_at = 0
    for i in range(60, len(candles) - 1):
        candle = candles[i]
        if position:
            d = position["direction"]
            entry = position["entry"]
            # Do not use a candle's high to activate a trailing stop and its low
            # to trigger that same stop: OHLC does not reveal which came first.
            exit_price, reason, new_peak = check_exit(position, candle)
            if exit_price is not None:
                net, gross, costs = net_pnl(d, entry, exit_price, notional)
                trades.append({"direction": "long" if d == 1 else "short",
                               "entry": entry, "exit": exit_price, "gross_pnl": gross,
                               "costs": costs, "net_pnl": net, "reason": reason,
                               "entry_time": position["entry_time"],
                               "exit_time": candle["close_time"]})
                if net < 0:
                    next_entry_at = candle["close_time"] + COOLDOWN_SECONDS * 1000
                position = None
            else:
                position["peak"] = new_peak
            continue

        if candle["close_time"] < next_entry_at:
            continue
        if candle["close_time"] - last_entry_at < ENTRY_INTERVAL_SECONDS * 1000:
            continue
        signal = evaluate_bybit_futures_signal(candles[:i + 1])
        direction = signal.get("direction", 0)
        if direction not in (-1, 1):
            continue
        next_candle = candles[i + 1]
        position = {"direction": direction, "entry": next_candle["open"],
                    "entry_time": next_candle["start"], "peak": 0.0}
        last_entry_at = next_candle["start"]

    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    losses = sum(1 for t in trades if t["net_pnl"] <= 0)
    total_net = sum(t["net_pnl"] for t in trades)
    gross_profit = sum(t["net_pnl"] for t in trades if t["net_pnl"] > 0)
    gross_loss = -sum(t["net_pnl"] for t in trades if t["net_pnl"] < 0)
    return {"candles": len(candles), "leverage": leverage, "margin_usdt": MARGIN,
            "notional_usdt": notional, "closed_trades": len(trades), "wins": wins,
            "losses": losses, "win_rate_pct": 100 * wins / len(trades) if trades else 0,
            "net_pnl_usdt": total_net, "profit_factor": gross_profit / gross_loss if gross_loss else None,
            "average_net_trade_usdt": total_net / len(trades) if trades else 0,
            "fees_and_slippage_usdt": sum(t["costs"] for t in trades),
            "exit_reasons": {r: sum(1 for t in trades if t["reason"] == r)
                             for r in ("stop_loss", "take_profit", "trailing_stop")},
            "trades": trades}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="SOLUSDT", choices=("SOLUSDT", "BTCUSDT", "ETHUSDT", "BNBUSDT"))
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--leverage", type=int, default=DEFAULT_LEVERAGE)
    parser.add_argument("--output", default="bybit_backtest_results.json")
    args = parser.parse_args()
    if args.days < 2 or args.days > 90 or not 1 <= args.leverage <= 20:
        parser.error("days must be 2-90 and leverage 1-20")
    candles = fetch_history(args.symbol, args.days)
    result = backtest(candles, args.leverage)
    result.update({"symbol": args.symbol, "days_requested": args.days,
                   "first_candle_ms": candles[0]["start"],
                   "last_candle_ms": candles[-1]["close_time"],
                   "assumptions": "5m candles; completed-candle signals; next-open entries; 0.05% fee and 0.02% slippage per side; stop prioritized on ambiguous OHLC bars; funding excluded"})
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    summary = {k: v for k, v in result.items() if k != "trades"}
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
