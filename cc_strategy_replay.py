"""Compare Capital Connect paper entry rules against Binance USD-M trade history.

Download daily aggregate-trade ZIPs from Binance Public Data and funding-rate
JSON arrays from /fapi/v1/fundingRate into DATA_DIR. Name the funding files
SOLUSDT-funding.json and BSBUSDT-funding.json. The funding arrays must cover
both UTC replay windows. The replay samples the last trade every 15 seconds
to approximate the demo's quote polling, then applies the app's stop-loss,
take-profit, trailing exit and re-entry delay to all strategies. Positions
still open at the end of each window are marked closed at the last sample.

Fees and slippage are fixed assumptions per side. Funding uses the historical
mark price. Drawdown uses realized net P&L after each simulated close. Trading
data comes from the production public archive, while the app polls the demo
market feed. The replay does not simulate order books or liquidation.
"""

from argparse import ArgumentParser
from bisect import bisect_right
from collections import deque
from datetime import date, datetime, timedelta, timezone
import csv
import io
import json
from pathlib import Path
from zipfile import ZipFile

QUOTE_INTERVAL_MS = 15_000
FEE = 0.0005
SLIPPAGE = 0.0002
NOTIONAL = 30
BREAKOUT_WARMUP = 81
HOURLY_BREAKOUT_WARMUP = 961


def current_signal(history):
    spread = (sum(history[-5:]) / 5) / (sum(history[-20:]) / 20) - 1
    return (1 if spread > 0 else -1) if abs(spread) > .001 else 0


def breakout_signal(history):
    if len(history) < BREAKOUT_WARMUP:
        return 0
    price = history[-1]
    recent_range = history[-21:-1]
    trend = sum(history[-81:-1]) / 80
    if price > max(recent_range) * 1.0005 and price > trend * 1.0015:
        return 1
    if price < min(recent_range) * .9995 and price < trend * .9985:
        return -1
    return 0


def hourly_breakout(history):
    if len(history) < HOURLY_BREAKOUT_WARMUP:
        return 0
    price = history[-1]
    recent_range = history[-241:-1]
    trend = sum(history[:-1]) / 960
    if price > max(recent_range) * 1.001 and price > trend * 1.005:
        return 1
    if price < min(recent_range) * .999 and price < trend * .995:
        return -1
    return 0


def range_reversion(history):
    if len(history) < 241:
        return 0
    price = history[-1]
    center = sum(history[-241:-1]) / 240
    recent_center = sum(history[-61:-1]) / 60
    if abs(recent_center / center - 1) > .0025:
        return 0
    if price < center * .992 and price > history[-2]:
        return 1
    if price > center * 1.008 and price < history[-2]:
        return -1
    return 0


def selective_reversion(history):
    if len(history) < HOURLY_BREAKOUT_WARMUP:
        return 0
    prior = history[:-1]
    center = sum(prior) / 960
    recent_center = sum(prior[-240:]) / 240
    if abs(recent_center / center - 1) > .003:
        return 0
    threshold = .0125
    price = history[-1]
    if prior[-1] <= center * (1 - threshold) < price:
        return 1
    if prior[-1] >= center * (1 + threshold) > price:
        return -1
    return 0

def trend_pullback(history):
    if len(history) < HOURLY_BREAKOUT_WARMUP:
        return 0
    prior = history[:-1]
    fast = sum(prior[-120:]) / 120
    slow = sum(prior) / 960
    if fast >= slow * 1.008 and prior[-1] <= fast < history[-1]:
        return 1
    if fast <= slow * .992 and prior[-1] >= fast > history[-1]:
        return -1
    return 0


def sampled_quotes(data, symbol, start, end):
    day = start
    while day < end:
        archive = data / f'{symbol}-aggTrades-{day}.zip'
        cache = archive.with_suffix('.quotes')
        if not cache.exists():
            first_timestamp = int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp()) * 1000
            next_quote = first_timestamp
            last_price = None
            with ZipFile(archive) as bundle, bundle.open(bundle.namelist()[0]) as raw, cache.with_suffix('.tmp').open('w') as out:
                reader = csv.reader(io.TextIOWrapper(raw))
                if next(reader)[5] != 'transact_time':
                    raise ValueError(f'Unexpected aggregate-trade format in {archive}')
                for row in reader:
                    timestamp = int(row[5])
                    while next_quote < timestamp:
                        if last_price is not None:
                            out.write(f'{next_quote},{last_price}\n')
                        next_quote += QUOTE_INTERVAL_MS
                    last_price = row[1]
                while next_quote < first_timestamp + 86_400_000:
                    if last_price is not None:
                        out.write(f'{next_quote},{last_price}\n')
                    next_quote += QUOTE_INTERVAL_MS
            cache.with_suffix('.tmp').replace(cache)
        with cache.open() as file:
            for timestamp, price in csv.reader(file):
                yield int(timestamp), float(price)
        day += timedelta(days=1)


def costs(direction, entry, exit_price, opened, closed, funding, timestamps):
    quantity = NOTIONAL / entry
    adjusted_entry = entry * (1 + direction * SLIPPAGE)
    adjusted_exit = exit_price * (1 - direction * SLIPPAGE)
    gross = direction * quantity * (exit_price - entry)
    fees = quantity * FEE * (adjusted_entry + adjusted_exit)
    slippage = quantity * SLIPPAGE * (entry + exit_price)
    funding_cost = direction * quantity * sum(
        float(record['fundingRate']) * float(record['markPrice'])
        for record in funding[bisect_right(timestamps, opened):bisect_right(timestamps, closed)]
    )
    return gross, gross - fees - slippage - funding_cost


def replay(data, symbol, start, end, signal, funding, loss_cooldown_minutes=0):
    timestamps = [int(record['fundingTime']) for record in funding]
    samples = deque(maxlen=HOURLY_BREAKOUT_WARMUP)
    position = None
    next_entry = 0
    gross_total = net_total = peak_balance = max_drawdown = 0.
    trades = 0
    for timestamp, price in sampled_quotes(data, symbol, start, end):
        samples.append(price)
        if position is not None:
            direction, entry, opened = position
            move = direction * (price / entry - 1)
            peak = max(peak, move)
            if not (move <= -.01 or move >= .04 or (peak >= .01 and move <= peak - .005)):
                continue
            gross, net = costs(direction, entry, price, opened, timestamp, funding, timestamps)
            if loss_cooldown_minutes:
                _, net_before_funding = costs(direction, entry, price, opened, timestamp, [], [])
                if net_before_funding < 0:
                    next_entry = max(next_entry, timestamp + loss_cooldown_minutes * 60_000)
            gross_total += gross
            net_total += net
            peak_balance = max(peak_balance, net_total)
            max_drawdown = max(max_drawdown, peak_balance - net_total)
            trades += 1
            position = None
        elif timestamp >= next_entry and len(samples) >= 20 and (direction := signal(list(samples))):
            position = direction, price, timestamp
            peak = 0.
            next_entry = timestamp + 900_000
    if position is not None:
        direction, entry, opened = position
        gross, net = costs(direction, entry, price, opened, timestamp, funding, timestamps)
        gross_total += gross
        net_total += net
        max_drawdown = max(max_drawdown, peak_balance - net_total)
        trades += 1
    return trades, round(gross_total, 2), round(net_total, 2), round(max_drawdown, 2)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('data_dir', type=Path)
    parser.add_argument('start', type=date.fromisoformat)
    parser.add_argument('split', type=date.fromisoformat)
    parser.add_argument('end', type=date.fromisoformat, help='exclusive end date')
    parser.add_argument('--loss-cooldown-minutes', type=int, default=0,
                        help='pause entries after a loss measured before funding')
    args = parser.parse_args()
    if args.loss_cooldown_minutes < 0:
        parser.error('the loss cooldown must be non-negative')
    if not args.start < args.split < args.end:
        parser.error('dates must be in increasing order')
    signals = (
        current_signal, breakout_signal, hourly_breakout, range_reversion,
        selective_reversion, trend_pullback,
    )
    print('symbol,from_utc,to_utc_exclusive,strategy,trades,gross_usdt,net_usdt,closed_trade_drawdown_usdt')
    for symbol in ('SOLUSDT', 'BSBUSDT'):
        funding = json.loads((args.data_dir / f'{symbol}-funding.json').read_text())
        funding = sorted(funding, key=lambda record: int(record['fundingTime']))
        for start, end in ((args.start, args.split), (args.split, args.end)):
            for signal in signals:
                metrics = replay(args.data_dir, symbol, start, end, signal, funding,
                                 args.loss_cooldown_minutes)
                print(symbol, start, end, signal.__name__, *metrics, sep=',', flush=True)


if __name__ == '__main__':
    main()
