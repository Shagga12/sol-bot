"""Historical OHLCV backtest for Capital Connect's closed-candle strategy.

Fetches public Binance USD-M futures candles, evaluates signals only on completed
bars, enters at the next bar open, and applies conservative intrabar exits.
No exchange orders are placed.
"""
import csv
import json
import os
import time
import urllib.request
import zipfile
import io
from datetime import datetime, timezone, timedelta

from cc_strategy import evaluate_closed_candles, MIN_CANDLES

BASE = "https://data.binance.vision/data/futures/um"
INTERVAL = "5m"
DAYS = int(os.getenv("BACKTEST_DAYS", "90"))
SYMBOLS = ("BTCUSDT", "SOLUSDT", "ETHUSDT", "BNBUSDT")
LEVERAGE = 3
NOTIONAL = 10.0 * LEVERAGE
FEE_RATE = 0.0005
SLIPPAGE_RATE = 0.0002
STOP_LOSS = 0.01
TAKE_PROFIT = 0.04
TRAIL_ACTIVATION = 0.01
TRAIL_DISTANCE = 0.005
ENTRY_INTERVAL_BARS = 3  # 15 minutes
LOSS_COOLDOWN_BARS = 6   # 30 minutes
TRAIN_FRACTION = 0.70
FIVE_MINUTES_MS = 5 * 60 * 1000


def fetch_candles(symbol, days):
    """Download official Binance USD-M monthly/daily archive ZIPs.

    The REST endpoint can return geo-restriction HTTP 451 on hosted runners.
    Binance publishes the same futures kline data through its public archive.
    """
    now = datetime.now(timezone.utc)
    first_day = (now - timedelta(days=days)).date()
    last_complete_day = (now - timedelta(days=1)).date()
    months = []
    cursor = first_day.replace(day=1)
    while cursor <= last_complete_day.replace(day=1):
        months.append(cursor)
        year = cursor.year + (cursor.month == 12)
        month = 1 if cursor.month == 12 else cursor.month + 1
        cursor = cursor.replace(year=year, month=month)
    rows = []
    for month_start in months:
        if month_start < now.date().replace(day=1):
            period = month_start.strftime("%Y-%m")
            path = f"monthly/klines/{symbol}/{INTERVAL}/{symbol}-{INTERVAL}-{period}.zip"
        else:
            path = None
        if path:
            urls = [f"{BASE}/{path}"]
        else:
            urls = []
        for url in urls:
            request = urllib.request.Request(url, headers={"User-Agent": "CapitalConnectBacktest/1.0"})
            with urllib.request.urlopen(request, timeout=60) as response:
                archive = zipfile.ZipFile(io.BytesIO(response.read()))
            for name in archive.namelist():
                if not name.lower().endswith(".csv"):
                    continue
                for row in csv.reader(io.TextIOWrapper(archive.open(name), encoding="utf-8")):
                    if not row or not row[0].strip().isdigit():
                        continue
                    rows.append(row)
            time.sleep(0.1)
    day = max(first_day, now.date().replace(day=1))
    while day <= last_complete_day:
        date_text = day.strftime("%Y-%m-%d")
        path = f"daily/klines/{symbol}/{INTERVAL}/{symbol}-{INTERVAL}-{date_text}.zip"
        url = f"{BASE}/{path}"
        request = urllib.request.Request(url, headers={"User-Agent": "CapitalConnectBacktest/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                archive = zipfile.ZipFile(io.BytesIO(response.read()))
            for name in archive.namelist():
                if not name.lower().endswith(".csv"):
                    continue
                for row in csv.reader(io.TextIOWrapper(archive.open(name), encoding="utf-8")):
                    if not row or not row[0].strip().isdigit():
                        continue
                    rows.append(row)
        except Exception as error:
            raise RuntimeError(f"Could not retrieve Binance archive for {symbol} {date_text}: {type(error).__name__}") from error
        day += timedelta(days=1)
        time.sleep(0.1)

    start_ms = int((now - timedelta(days=days)).timestamp() * 1000)
    end_ms = int(now.timestamp() * 1000)
    unique = {}
    for row in rows:
        open_time = int(row[0])
        close_time = int(row[6])
        if open_time < start_ms or close_time >= end_ms:
            continue
        unique[open_time] = {
            "open_time": open_time, "open": float(row[1]),
            "high": float(row[2]), "low": float(row[3]),
            "close": float(row[4]), "volume": float(row[5]),
            "close_time": close_time,
        }
    return [unique[k] for k in sorted(unique)]



def build_completed_timeframe(candles, factor):
    """Return higher-timeframe candles available after each 5m candle closes.

    Buckets are aligned to UTC epoch boundaries. Incomplete buckets are never
    exposed to the strategy, preventing higher-timeframe look-ahead.
    """
    aggregated = []
    completed_count = [0] * len(candles)
    buckets = {}
    expected_ms = factor * FIVE_MINUTES_MS
    for index, candle in enumerate(candles):
        bucket_id = candle["open_time"] // expected_ms
        bucket = buckets.setdefault(bucket_id, [])
        bucket.append(candle)
        if len(bucket) == factor:
            first, last = bucket[0], bucket[-1]
            contiguous = all(
                bucket[j]["open_time"] - bucket[j - 1]["open_time"] == FIVE_MINUTES_MS
                for j in range(1, factor)
            )
            if contiguous and last["close_time"] >= first["open_time"] + expected_ms - 1:
                aggregated.append({
                    "open_time": first["open_time"], "open": first["open"],
                    "high": max(row["high"] for row in bucket),
                    "low": min(row["low"] for row in bucket),
                    "close": last["close"], "volume": sum(row["volume"] for row in bucket),
                    "close_time": last["close_time"],
                })
        completed_count[index] = len(aggregated)
    return aggregated, completed_count


def confirmed_direction(candles, index, htf15, count15, htf60, count60):
    """Require 5m entry signal to agree with completed 15m and 1h signals."""
    signal = evaluate_closed_candles(candles[max(0, index - 79):index + 1])
    direction = signal.get("direction", 0)
    if direction not in (-1, 1):
        return 0
    n15, n60 = count15[index], count60[index]
    if n15 < MIN_CANDLES or n60 < MIN_CANDLES:
        return 0
    signal15 = evaluate_closed_candles(htf15[:n15])
    signal60 = evaluate_closed_candles(htf60[:n60])
    if signal15.get("direction") == direction and signal60.get("direction") == direction:
        return direction
    return 0

def evaluate_period(candles, start, end, label, use_htf=False, htf_data=None, side_filter=None):
    trades = []
    position = None
    next_entry = start
    # At index i, strategy sees candle i closed; entry executes at i+1 open.
    for i in range(max(start, MIN_CANDLES), min(end, len(candles) - 1)):
        candle = candles[i]
        next_bar = candles[i + 1]
        if position:
            direction = position["direction"]
            entry = position["entry"]
            # Longs profit on highs and lose on lows; shorts are the reverse.
            favorable = ((candle["high"] - entry) / entry if direction == 1
                         else (entry - candle["low"]) / entry)
            adverse = ((candle["low"] - entry) / entry if direction == 1
                       else (entry - candle["high"]) / entry)
            # Use only the trailing peak established by PRIOR candles. This avoids
            # assuming the favorable extreme happened before the adverse extreme
            # inside the same 5m candle.
            stop_level = -STOP_LOSS
            if position["peak"] >= TRAIL_ACTIVATION:
                stop_level = max(stop_level, position["peak"] - TRAIL_DISTANCE)
            # Conservative ordering: stop wins if stop and target are both touched.
            stop_hit = adverse <= stop_level
            target_hit = favorable >= TAKE_PROFIT
            exit_price = None
            reason = None
            if stop_hit:
                exit_price = entry * (1 + direction * stop_level)
                reason = "trailing_stop" if stop_level > -STOP_LOSS else "stop_loss"
            elif target_hit:
                exit_price = entry * (1 + direction * TAKE_PROFIT)
                reason = "take_profit"
            if exit_price is not None:
                qty = NOTIONAL / entry
                gross = direction * qty * (exit_price - entry)
                entry_fill = entry * (1 + direction * SLIPPAGE_RATE)
                exit_fill = exit_price * (1 - direction * SLIPPAGE_RATE)
                fees = qty * FEE_RATE * (entry_fill + exit_fill)
                slippage = qty * SLIPPAGE_RATE * (entry + exit_price)
                net = gross - fees - slippage
                trades.append({
                    "symbol": label, "side": "long" if direction == 1 else "short",
                    "entry_time": datetime.fromtimestamp(position["time"] / 1000, timezone.utc).isoformat(),
                    "exit_time": datetime.fromtimestamp(candle["close_time"] / 1000, timezone.utc).isoformat(),
                    "entry": round(entry, 8), "exit": round(exit_price, 8),
                    "gross_pnl": gross, "fees": fees, "slippage": slippage,
                    "net_pnl": net, "reason": reason,
                })
                position = None
                next_entry = i + (LOSS_COOLDOWN_BARS if net < 0 else ENTRY_INTERVAL_BARS)
                continue
            # Update trailing peak only after this candle's exits have been
            # evaluated; a newly activated trail can trigger from the next bar.
            position["peak"] = max(position["peak"], favorable)
            # Open position remains; do not re-enter.
            continue
        if i < next_entry:
            continue
        if use_htf:
            htf15, count15, htf60, count60 = htf_data
            direction = confirmed_direction(candles, i, htf15, count15, htf60, count60)
        else:
            signal = evaluate_closed_candles(candles[max(0, i - 79):i + 1])
            direction = signal.get("direction", 0)
        if direction not in (-1, 1):
            continue
        if side_filter == "long" and direction != 1:
            continue
        if side_filter == "short" and direction != -1:
            continue
        position = {
            "direction": direction, "entry": next_bar["open"],
            "time": next_bar["open_time"], "peak": 0.0,
        }
    # Do not force-close at period boundary; open trades are excluded and disclosed.
    return trades, position is not None


def metrics(trades):
    pnls = [t["net_pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    equity = peak = 1000.0
    max_dd = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak if peak else 0.0)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "trades": len(pnls),
        "net_pnl_usdt": round(sum(pnls), 4),
        "ending_balance_usdt": round(1000 + sum(pnls), 4),
        "win_rate_pct": round(100 * len(wins) / len(pnls), 2) if pnls else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else (None if not wins else "infinite"),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "average_trade_usdt": round(sum(pnls) / len(pnls), 4) if pnls else 0.0,
        "gross_profit_usdt": round(gross_profit, 4),
        "gross_loss_usdt": round(gross_loss, 4),
    }


def main():
    all_results = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "venue": "Binance USD-M Futures public market data",
        "interval": INTERVAL, "requested_days": DAYS,
        "assumptions": {
            "starting_balance_usdt": 1000, "notional_per_trade_usdt": NOTIONAL,
            "leverage_label": LEVERAGE, "fee_rate_per_side": FEE_RATE,
            "slippage_rate_per_side": SLIPPAGE_RATE,
            "stop_loss_pct": STOP_LOSS * 100, "take_profit_pct": TAKE_PROFIT * 100,
            "trailing_activation_pct": TRAIL_ACTIVATION * 100,
            "trailing_distance_pct": TRAIL_DISTANCE * 100,
            "intrabar_rule": "stop wins if stop and target are both touched",
            "funding": "excluded; results may overstate futures performance",
            "liquidation": "not simulated; fixed notional is small relative to assumed account",
            "open_positions": "not force-closed at split boundaries; disclosed separately",
            "execution": "signal at completed candle close, entry next candle open",
        },
        "symbols": {},
    }
    combined_csv = []
    directional_csv = []
    for symbol in SYMBOLS:
        candles = fetch_candles(symbol, DAYS)
        if len(candles) < MIN_CANDLES + 20:
            raise RuntimeError(f"{symbol}: only {len(candles)} candles fetched")
        split = int(len(candles) * TRAIN_FRACTION)
        # Test segment includes prior candles only as indicator warm-up.
        train_trades, train_open = evaluate_period(candles, MIN_CANDLES, split, symbol)
        test_trades, test_open = evaluate_period(candles, split, len(candles) - 1, symbol)
        htf15, count15 = build_completed_timeframe(candles, 3)
        htf60, count60 = build_completed_timeframe(candles, 12)
        htf_data = (htf15, count15, htf60, count60)
        filtered_train, filtered_train_open = evaluate_period(
            candles, MIN_CANDLES, split, symbol, use_htf=True, htf_data=htf_data)
        filtered_test, filtered_test_open = evaluate_period(
            candles, split, len(candles) - 1, symbol, use_htf=True, htf_data=htf_data)
        directional = {}
        for side in ("long", "short"):
            side_train, side_train_open = evaluate_period(
                candles, MIN_CANDLES, split, symbol, side_filter=side)
            side_test, side_test_open = evaluate_period(
                candles, split, len(candles) - 1, symbol, side_filter=side)
            side_htf_train, side_htf_train_open = evaluate_period(
                candles, MIN_CANDLES, split, symbol, use_htf=True, htf_data=htf_data, side_filter=side)
            side_htf_test, side_htf_test_open = evaluate_period(
                candles, split, len(candles) - 1, symbol, use_htf=True, htf_data=htf_data, side_filter=side)
            directional[side] = {
                "train": metrics(side_train), "test": metrics(side_test),
                "open_at_train_end_excluded": side_train_open,
                "open_at_test_end_excluded": side_test_open,
                "test_exit_reasons": {reason: metrics([t for t in side_test if t["reason"] == reason]) for reason in sorted({t["reason"] for t in side_test})},
                "test_holding_minutes_mean": round(sum((datetime.fromisoformat(t["exit_time"]) - datetime.fromisoformat(t["entry_time"])).total_seconds() / 60 for t in side_test) / len(side_test), 2) if side_test else 0,
                "15m_1h_confirmed": {
                    "train": metrics(side_htf_train), "test": metrics(side_htf_test),
                    "open_at_train_end_excluded": side_htf_train_open,
                    "open_at_test_end_excluded": side_htf_test_open,
                    "test_exit_reasons": {reason: metrics([t for t in side_htf_test if t["reason"] == reason]) for reason in sorted({t["reason"] for t in side_htf_test})},
                },
            }
            for trade in side_train:
                trade["period"] = "train"
                trade["analysis_scope"] = side
                directional_csv.append(trade)
            for trade in side_test:
                trade["period"] = "test"
                trade["analysis_scope"] = side
                directional_csv.append(trade)
        for t in train_trades:
            t["period"] = "train"
            combined_csv.append(t)
        for t in test_trades:
            t["period"] = "test"
            combined_csv.append(t)
        all_results["symbols"][symbol] = {
            "candles": len(candles),
            "from_utc": datetime.fromtimestamp(candles[0]["open_time"] / 1000, timezone.utc).isoformat(),
            "to_utc": datetime.fromtimestamp(candles[-1]["close_time"] / 1000, timezone.utc).isoformat(),
            "baseline": {
                "train": metrics(train_trades), "test": metrics(test_trades),
                "open_at_train_end_excluded": train_open,
                "open_at_test_end_excluded": test_open,
            },
            "baseline_by_direction": directional,
            "higher_timeframe_confirmed": {
                "confirmation": "completed 15m and 1h signals must agree with 5m",
                "train": metrics(filtered_train), "test": metrics(filtered_test),
                "open_at_train_end_excluded": filtered_train_open,
                "open_at_test_end_excluded": filtered_test_open,
            },
        }
    os.makedirs("backtest-results", exist_ok=True)
    with open("backtest-results/summary.json", "w") as f:
        json.dump(all_results, f, indent=2)
    with open("backtest-results/trades.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "symbol", "period", "analysis_scope", "side", "entry_time", "exit_time", "entry",
            "exit", "gross_pnl", "fees", "slippage", "net_pnl", "reason"])
        writer.writeheader()
        writer.writerows(combined_csv + directional_csv)
    print(json.dumps(all_results, indent=2))


if __name__ == "__main__":
    main()
