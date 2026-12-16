import math
import os, json, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hmac import compare_digest
from urllib.parse import urlsplit
from uuid import uuid4
import base64

from cc_demo_ledger import PaperLedger, PaperStateConflict
from bybit_market_data import fetch_ticker_price, fetch_closed_candles as fetch_bybit_closed_candles
from bybit_strategy import evaluate_bybit_futures_signal
from bybit_demo_client import BybitDemoClient, BybitDemoAPIError
from bybit_demo_roundtrip import run_demo_roundtrip
from bybit_demo_auto_executor import execute_strategy_signal

LOCK=threading.RLock()
STARTING_BALANCE = 1000.
DEFAULT_STATE = dict(running=False, symbol='SOLUSDT', leverage=3, position=None, exchange_position=None, next_entry_at=0, last_signal_candle=0)
S = dict(DEFAULT_STATE, price=None, balance=STARTING_BALANCE, trades=[], error='', history=[], pnl=None, strategy_required=False, strategy_data_ready=False, strategy_signal=None, bybit_demo_api_status='not_configured', bybit_demo_api_message='Demo API credentials not configured', bybit_order_test_status='not_run', bybit_order_test_message='No Bybit Demo order test run yet')
ENTRY_INTERVAL_SECONDS=900
LOSS_COOLDOWN_SECONDS = 1800
MAX_QUOTE_AGE_SECONDS = 45
SIGNAL_SAMPLE_COUNT = 20
SIGNAL_THRESHOLD = .0015
SIGNAL_CONFIRMATION_TICKS = 3
ESTIMATED_FEE_RATE = .0005
ESTIMATED_SLIPPAGE_RATE = .0002
ledger = None
state_version = None
pending_close = None
signal_candidate = 0
signal_confirmations = 0


class PaperStorageError(Exception):
    pass


def restore_ledger(store):
    global state_version, pending_close
    version, state, trades, realized_pnl = store.restore()
    state_version = version
    pending_close = None
    S.update(DEFAULT_STATE)
    S.update(state, balance=STARTING_BALANCE + realized_pnl, trades=trades,
             pnl=None, price=None, history=[])
    S.pop('last_quote_at', None)
    S.update(strategy_required=False, strategy_data_ready=False, strategy_signal=None)
    print(f'PAPER_DB_AUDIT closed_trades={len(trades)} '
          f'realized_pnl_usdt={realized_pnl:.4f} '
          f'demo_balance_usdt={S["balance"]:.4f} '
          f'bot={"running" if S["running"] else "stopped"} '
          f'open_position={"yes" if S["position"] else "no"}', flush=True)


def save_state(changes, closed_trade=None, version=None):
    global state_version
    state = {key: S.get(key, default) for key, default in DEFAULT_STATE.items()}
    state.update(changes)
    if ledger is not None:
        version = version or uuid4()
        try:
            ledger.save(state_version, version, state, closed_trade)
        except PaperStateConflict:
            restore_ledger(ledger)
            raise PaperStorageError('Bot state changed. Please try again.') from None
        except Exception:
            raise PaperStorageError('Could not save paper bot state. Please try again.') from None
        state_version = version
    S.update(state)


def open_position(price, direction, leverage, *, source='manual', signal_candle=None):
    position = dict(entry=price, direction=direction, margin=10.0, notional=10*leverage, peak=0., source=source,
                     opened_at=time.time())
    next_entry_at = max(S.get('next_entry_at', 0), time.time() + ENTRY_INTERVAL_SECONDS)
    changes = dict(position=position, leverage=leverage, next_entry_at=next_entry_at)
    if signal_candle is not None:
        changes['last_signal_candle'] = signal_candle
    save_state(changes)
    _, costs = paper_pnl(position, price)
    S['pnl'] = -costs


def has_fresh_quote():
    return S['price'] is not None and time.monotonic() - S.get('last_quote_at', float('-inf')) <= MAX_QUOTE_AGE_SECONDS


def automatic_entry_status(now):
    if S.get('exchange_position'):
        return {'phase': 'exchange_position_open'}
    if S['position']:
        return {'phase': 'position_open'}
    if not S['running']:
        return {'phase': 'stopped'}
    if not has_fresh_quote():
        return {'phase': 'waiting_for_price'}
    if S['balance'] < 10:
        return {'phase': 'insufficient_balance'}
    seconds_remaining = math.ceil(S.get('next_entry_at', 0) - now)
    if seconds_remaining > 0:
        return {'phase': 'cooldown', 'seconds_remaining': seconds_remaining}
    if S.get('strategy_required'):
        if not S.get('strategy_data_ready'):
            return {'phase': 'waiting_for_candles'}
        signal = S.get('strategy_signal') or {}
        if signal.get('direction') not in (-1, 1):
            return {'phase': 'waiting_for_signal', 'reason': signal.get('reason', 'no_confluence'),
                    'metrics': signal.get('metrics', {})}
        return {'phase': 'signal_ready', 'direction': signal['direction'],
                'candle_id': signal.get('candle_id'), 'metrics': signal.get('metrics', {})}
    history = S['history']
    if len(history) <= SIGNAL_SAMPLE_COUNT:
        return {'phase': 'warming_up', 'samples': len(history), 'required': SIGNAL_SAMPLE_COUNT}
    fast = sum(history[-5:]) / 5
    slow = sum(history[-SIGNAL_SAMPLE_COUNT:]) / SIGNAL_SAMPLE_COUNT
    spread = fast / slow - 1
    direction = 1 if spread > 0 else -1
    recent = history[-5:]
    aligned_moves = sum(1 for previous, current in zip(recent, recent[1:])
                        if direction * (current - previous) > 0)
    price_vs_slow = S['price'] / slow - 1
    trend_aligned = direction * price_vs_slow > 0
    if abs(spread) <= SIGNAL_THRESHOLD or not trend_aligned or aligned_moves < 3:
        return {'phase': 'waiting_for_signal', 'spread_pct': spread * 100,
                'threshold_pct': SIGNAL_THRESHOLD * 100,
                'aligned_moves': aligned_moves, 'trend_aligned': trend_aligned}
    return {'phase': 'signal_ready', 'direction': direction,
            'aligned_moves': aligned_moves, 'trend_aligned': trend_aligned}


def paper_pnl(position, price):
    entry = position['entry']
    direction = position['direction']
    quantity = position['notional'] / entry
    gross_pnl = direction * quantity * (price - entry)
    entry_fill = entry * (1 + direction * ESTIMATED_SLIPPAGE_RATE)
    exit_fill = price * (1 - direction * ESTIMATED_SLIPPAGE_RATE)
    fees = quantity * ESTIMATED_FEE_RATE * (entry_fill + exit_fill)
    slippage = quantity * ESTIMATED_SLIPPAGE_RATE * (entry + price)
    return gross_pnl, fees + slippage


def close_position(price, reason='manual'):
    global pending_close
    if pending_close is None:
        position = S['position']
        gross_pnl, costs = paper_pnl(position, price)
        realized_pnl = gross_pnl - costs
        closed_at = time.time()
        trade = dict(position, exit=price, pnl=round(realized_pnl, 4), symbol=S['symbol'],
                     gross_pnl=round(gross_pnl, 4), estimated_costs=round(costs, 4),
                     exit_reason=reason, holding_seconds=round(max(0, closed_at - position.get('opened_at', closed_at)), 1),
                     closed_at=closed_at)
        pending_close = (uuid4(), trade, realized_pnl)

    version, trade, realized_pnl = pending_close
    changes = dict(position=None)
    if realized_pnl < 0:
        changes['next_entry_at'] = max(S.get('next_entry_at', 0), trade['closed_at'] + LOSS_COOLDOWN_SECONDS)
    save_state(changes, closed_trade=pending_close, version=version)

    S['balance'] += realized_pnl
    S['trades'].append(trade)
    S['pnl'] = None
    pending_close = None


def tick(price):
    global signal_candidate, signal_confirmations
    s=S
    s['price']=price
    s['last_quote_at'] = time.monotonic()
    h=s['history']; h.append(price); del h[:-120]
    if s.get('exchange_position'):
        current = s['exchange_position']
        s['pnl'] = float(current.get('unrealisedPnl', '0') or '0')
        return
    p=s['position']
    if p:
        d=p['direction']; move=d*(price/p['entry']-1)
        peak=max(p['peak'],move)
        gross_pnl, costs = paper_pnl(p, price)
        s['pnl'] = gross_pnl - costs
        exit_reason = None
        if pending_close is not None:
            exit_reason = 'retry_pending_close'
        elif move <= -.01:
            exit_reason = 'stop_loss'
        elif move >= .04:
            exit_reason = 'take_profit'
        elif peak >= .01 and move <= peak-.005:
            exit_reason = 'trailing_stop'
        if exit_reason is not None:
            close_position(price, reason=exit_reason)
            trade = s['trades'][-1] if s['trades'] else {}
            print('PAPER_TRADE_CLOSED ' + json.dumps({
                'symbol': trade.get('symbol'), 'direction': 'long' if trade.get('direction') == 1 else 'short',
                'entry': trade.get('entry'), 'exit': trade.get('exit'),
                'gross_pnl_usdt': trade.get('gross_pnl'), 'estimated_costs_usdt': trade.get('estimated_costs'),
                'net_pnl_usdt': trade.get('pnl'), 'exit_reason': trade.get('exit_reason'),
                'holding_seconds': trade.get('holding_seconds')
            }, sort_keys=True), flush=True)
        elif peak >= .01 and peak > p['peak']:
            save_state(dict(position=dict(p, peak=peak)))
    elif s['running']:
        status = automatic_entry_status(time.time())
        if status['phase'] == 'signal_ready':
            direction = status['direction']
            candle_id = status.get('candle_id')
            if s.get('strategy_required'):
                if candle_id and candle_id != s.get('last_signal_candle'):
                    s['last_signal_candle'] = candle_id
                    if os.environ.get('BYBIT_DEMO_AUTO_TRADING_ENABLED', '').lower() != 'true':
                        open_position(price, direction, s['leverage'], source='automatic',
                                      signal_candle=candle_id)
                        print('Automatic paper entry: ' + s['symbol'] + ' direction=' + str(direction), flush=True)
                    else:
                        try:
                            result = execute_strategy_signal(s['symbol'], direction, s['leverage'])
                            s['exchange_position'] = result
                            s['error'] = ''
                            print('BYBIT_AUTO_ENTRY_VERIFIED ' + json.dumps(result, sort_keys=True), flush=True)
                        except BybitDemoAPIError as error:
                            s['error'] = 'Bybit Demo automatic entry blocked/failed: ' + str(error)
                            print('BYBIT_AUTO_ENTRY_FAILED ' + str(error), flush=True)
            else:
                if signal_candidate == direction:
                    signal_confirmations += 1
                else:
                    signal_candidate = direction
                    signal_confirmations = 1
                if signal_confirmations >= SIGNAL_CONFIRMATION_TICKS:
                    open_position(price, direction, s['leverage'], source='automatic')
                    side = 'long' if direction == 1 else 'short'
                    print(f'Automatic paper entry: {s["symbol"]} {side} at {price} '
                          f'after {signal_confirmations} confirmed signals', flush=True)
                    signal_candidate = 0
                    signal_confirmations = 0
        else:
            signal_candidate = 0
            signal_confirmations = 0
    else:
        signal_candidate = 0
        signal_confirmations = 0


def fetch_closed_candles(symbol):
    return fetch_bybit_closed_candles(symbol, interval='5', limit=80)


def bybit_demo_api_worker():
    while True:
        api_key = os.environ.get('BYBIT_DEMO_API_KEY', '')
        api_secret = os.environ.get('BYBIT_DEMO_API_SECRET', '')
        if not api_key or not api_secret:
            with LOCK:
                S['bybit_demo_api_status'] = 'not_configured'
                S['bybit_demo_api_message'] = 'Add BYBIT_DEMO_API_KEY and BYBIT_DEMO_API_SECRET in Render to verify private Demo API access.'
        else:
            try:
                result = BybitDemoClient(api_key, api_secret).connection_check()
                with LOCK:
                    S['bybit_demo_api_status'] = 'connected'
                    S['bybit_demo_api_message'] = 'Private Bybit Demo API authenticated; open linear positions: ' + str(result['position_count'])
            except BybitDemoAPIError as error:
                with LOCK:
                    S['bybit_demo_api_status'] = 'failed'
                    S['bybit_demo_api_message'] = str(error)
            except Exception as error:
                with LOCK:
                    S['bybit_demo_api_status'] = 'failed'
                    S['bybit_demo_api_message'] = 'Private Demo API check failed (' + type(error).__name__ + ').'
        time.sleep(300)


_last_bybit_protection_diag_at = 0

def worker():
    while True:
        with LOCK:
            symbol = S['symbol']
            S['strategy_required'] = True
            S['strategy_data_ready'] = False
        try:
            price = fetch_ticker_price(symbol)
            if not 0 < price < float('inf'):
                raise ValueError('invalid price')

            signal = None
            candle_error = None
            try:
                candles = fetch_closed_candles(symbol)
                if not candles:
                    raise ValueError('no completed candles')
                signal = evaluate_bybit_futures_signal(candles)
                signal['candle_id'] = candles[-1]['close_time']
            except Exception as error:
                candle_error = error

            exchange_position = None
            if os.environ.get('BYBIT_DEMO_AUTO_TRADING_ENABLED', '').lower() == 'true':
                api = BybitDemoClient(os.environ.get('BYBIT_DEMO_TRADE_API_KEY', ''),
                                      os.environ.get('BYBIT_DEMO_TRADE_API_SECRET', ''))
                rows = api.get_linear_positions(symbol)
                exchange_position = next(
                    (row for row in rows if float(row.get('size', '0') or '0') != 0), None)
                if exchange_position:
                    global _last_bybit_protection_diag_at
                    now = time.time()
                    if now - _last_bybit_protection_diag_at >= 60:
                        open_orders = api.get_open_orders(symbol)
                        recent_orders = api.get_order_history(symbol, limit=10)
                        print('BYBIT_DEMO_PROTECTION_DIAGNOSTIC ' + json.dumps({
                            'symbol': symbol,
                            'side': exchange_position.get('side'),
                            'size': exchange_position.get('size'),
                            'markPrice': exchange_position.get('markPrice'),
                            'avgPrice': exchange_position.get('avgPrice'),
                            'stopLoss': exchange_position.get('stopLoss'),
                            'takeProfit': exchange_position.get('takeProfit'),
                            'openOrders': [{
                                'orderId': o.get('orderId'),
                                'orderStatus': o.get('orderStatus'),
                                'stopOrderType': o.get('stopOrderType'),
                                'triggerPrice': o.get('triggerPrice'),
                                'triggerBy': o.get('triggerBy'),
                                'reduceOnly': o.get('reduceOnly'),
                                'closeOnTrigger': o.get('closeOnTrigger')
                            } for o in open_orders],
                            'recentOrders': [{
                                'orderStatus': o.get('orderStatus'),
                                'stopOrderType': o.get('stopOrderType'),
                                'triggerPrice': o.get('triggerPrice'),
                                'rejectReason': o.get('rejectReason'),
                                'avgPrice': o.get('avgPrice'),
                                'cumExecQty': o.get('cumExecQty')
                            } for o in recent_orders[:10]]
                        }, sort_keys=True), flush=True)
                        _last_bybit_protection_diag_at = now

            with LOCK:
                if S['symbol'] == symbol:
                    if os.environ.get('BYBIT_DEMO_AUTO_TRADING_ENABLED', '').lower() == 'true':
                        previous_exchange_position = S.get('exchange_position')
                        S['exchange_position'] = exchange_position
                        if exchange_position:
                            S['pnl'] = float(exchange_position.get('unrealisedPnl', '0') or '0')
                            print('BYBIT_EXCHANGE_POSITION_RECONCILED ' + json.dumps({
                                'symbol': symbol, 'side': exchange_position.get('side'),
                                'size': exchange_position.get('size'),
                                'avgPrice': exchange_position.get('avgPrice'),
                                'stopLoss': exchange_position.get('stopLoss'),
                                'takeProfit': exchange_position.get('takeProfit')
                            }, sort_keys=True), flush=True)
                        elif previous_exchange_position:
                            S['pnl'] = None
                            print('BYBIT_EXCHANGE_POSITION_CLOSED symbol=' + symbol, flush=True)
                    if signal is not None:
                        S['strategy_signal'] = signal
                        S['strategy_data_ready'] = True
                    else:
                        S['strategy_data_ready'] = False
                    # Keep managing open positions even if the candle endpoint fails.
                    tick(price)
                    S['error'] = ('Strategy candle feed unavailable: ' + type(candle_error).__name__
                                  if candle_error else '')
        except PaperStorageError as e:
            with LOCK:
                S['error'] = str(e)
        except Exception as e:
            with LOCK:
                S['strategy_data_ready'] = False
                S['error'] = 'Bybit market feed unavailable: ' + type(e).__name__
        time.sleep(15)
PAGE='''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>body{background:#10151d;color:#e9edf4;font:16px system-ui;margin:24px}section{background:#1b2430;padding:20px;border-radius:12px;margin:12px 0}button,select,input{padding:12px;margin:5px;background:#263443;color:white;border:1px solid #526174;border-radius:6px}button{background:#087d55}button.stop{background:#a52e40}button:disabled{opacity:.55}pre{white-space:pre-wrap}canvas{width:100%;height:180px}</style><h1>Capital Connect</h1><p>BYBIT USDT PERPETUAL • BYBIT DEMO AUTO EXECUTION</p><section><select id="pair"><option>SOLUSDT</option><option>BTCUSDT</option><option>ETHUSDT</option><option>BNBUSDT</option></select><label>Leverage <input id="lev" type="number" min="1" max="20" value="3"></label><button onclick="cmd('apply')">Apply Settings</button><button onclick="cmd('start')">Start</button><button class="stop" onclick="cmd('stop')">Stop</button><p>Apply Settings saves pair and leverage without starting automatic entries. Start enables automatic entries.</p><p>10 USDT margin · 3× default leverage · 1% stop-loss · 4% take-profit</p></section><section><h2 id="bot-status" role="status">Checking bot status…</h2><p id="entry-status"></p><p id="bybit-api-status">Private Bybit Demo API: not configured</p><p id="bybit-order-test">Bybit Demo order test: not run</p><button id="bybit-demo-test" onclick="cmd('bybit_test')">Run Bybit Demo order test (max $15, 1×)</button><p>Manual test only: submits one small SOLUSDT Demo market buy and immediately sends a reduce-only close. Does not enable automatic exchange trading.</p><p>Automatic entries pause for 30 minutes after a paper loss.</p><h2 id="price"></h2><canvas id="chart" width="600" height="180"></canvas><p id="bal"></p><p id="pnl"></p><p id="realized-pnl"></p><p>Paper estimates use 0.05% fees and 0.02% slippage per side. Funding is excluded. Bybit market data only; no exchange orders or private API access.</p><p id="err" role="alert"></p></section><section><h3>Position and trade history</h3><p id="position"></p><button id="open-long" onclick="cmd('long')" disabled>Open paper long</button><button id="open-short" class="stop" onclick="cmd('short')" disabled>Open paper short</button><button id="close-position" class="stop" onclick="cmd('close')" disabled>Close paper position</button><p id="manual-settings"></p><h4>Closed paper trades</h4><div id="trades"></div></section><script>
const pair = document.getElementById('pair');
const leverage = document.getElementById('lev');
const botStatus = document.getElementById('bot-status');
const entryStatus = document.getElementById('entry-status');
const bybitApiStatus = document.getElementById('bybit-api-status');
const bybitOrderTest = document.getElementById('bybit-order-test');
const closeButton = document.getElementById('close-position');
const quote = document.getElementById('price');
const balance = document.getElementById('bal');
const openPnl = document.getElementById('pnl');
const feedError = document.getElementById('err');
const openButtons = [document.getElementById('open-long'), document.getElementById('open-short')];
const position = document.getElementById('position');
const manualSettings = document.getElementById('manual-settings');
const realizedPnl = document.getElementById('realized-pnl');
const tradeHistory = document.getElementById('trades');
const chart = document.getElementById('chart');
const controlButtons = [...document.querySelectorAll('button')];
let refreshVersion = 0;
let pendingCommand = false;
let controlError = '';
let hasPosition = false;
let canOpen = false;
let canClose = false;
let loadedSettings = false;

async function cmd(action) {
    if (pendingCommand) return;
    pendingCommand = true;
    refreshVersion++;
    controlError = '';
    controlButtons.forEach(button => button.disabled = true);
    botStatus.textContent = {apply: 'Saving settings…', start: 'Starting…', stop: 'Stopping…', close: 'Closing paper position…', long: 'Opening paper position…', short: 'Opening paper position…', bybit_test: 'Running Bybit Demo order test…'}[action];
    try {
        const response = await fetch('/control', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action, symbol: pair.value, leverage: Number(leverage.value)})
        });
        if (!response.ok) {
            controlError = response.status === 401
                ? 'Sign in to control the paper bot.'
                : await response.text() || 'The bot command failed.';
        }
    } catch {
        controlError = 'The bot command could not be confirmed.';
    } finally {
        pendingCommand = false;
        controlButtons.forEach(button => button.disabled = false);
        closeButton.disabled = !canClose;
        openButtons.forEach(button => button.disabled = !canOpen);
        await refresh();
    }
}

function describeEntry(entry) {
    switch (entry.phase) {
        case 'exchange_position_open': return 'Bybit Demo exchange position open; check exchange position details and protective orders.';
        case 'position_open': return 'Paper position open.';
        case 'waiting_for_price': return 'Waiting for a fresh demo price.';
        case 'waiting_for_candles': return 'Waiting for completed 5-minute Bybit linear candles.';
        case 'insufficient_balance': return 'Paper balance is below the 10 USDT needed for an entry.';
        case 'warming_up': return 'Collecting prices (' + entry.samples + '/' + entry.required + ') before checking for a signal.';
        case 'cooldown': {
            const minutes = Math.floor(entry.seconds_remaining / 60);
            const seconds = String(entry.seconds_remaining % 60).padStart(2, '0');
            return 'Next automatic entry eligible in ' + minutes + ':' + seconds + '.';
        }
        case 'waiting_for_signal':
            return 'Waiting for strategy confirmation (' + (entry.reason || 'no confluence') + ').';
        case 'signal_ready': return 'Entry signal detected. Checking at the next price update.';
        default: return '';
    }
}

function describeSource(source) {
    if (source === 'automatic') return ' · Automatic';
    if (source === 'manual') return ' · Manual';
    return '';
}

async function refresh() {
    if (pendingCommand) return;
    const version = ++refreshVersion;
    try {
        const response = await fetch('/state');
        if (!response.ok) throw new Error('State unavailable');
        const state = await response.json();
        if (version !== refreshVersion) return;
        botStatus.textContent = state.running ? 'RUNNING' : 'STOPPED';
        hasPosition = Boolean(state.position || state.exchange_position);
        canOpen = !hasPosition && state.quote_fresh && state.balance >= 10;
        canClose = Boolean(state.position) && state.quote_fresh;
        closeButton.disabled = !canClose;
        openButtons.forEach(button => button.disabled = !canOpen);
        if (!loadedSettings) {
            pair.value = state.symbol;
            leverage.value = state.leverage;
            loadedSettings = true;
        }
        entryStatus.textContent = describeEntry(state.automatic_entry);
        bybitApiStatus.textContent = 'Private Bybit Demo API: ' + state.bybit_demo_api_status + ' — ' + state.bybit_demo_api_message;
        bybitOrderTest.textContent = 'Bybit Demo order test: ' + state.bybit_order_test_status + ' — ' + state.bybit_order_test_message;
        quote.textContent = state.symbol + ' ' + (state.price ?? 'Waiting for price');
        balance.textContent = 'Demo balance: ' + state.balance.toFixed(2) + ' USDT';
        openPnl.textContent = 'Est. open P&L after fees and slippage: ' + (state.pnl === null ? '—' : state.pnl.toFixed(4) + ' USDT');
        const hasLegacyTrades = state.trades.some(trade => trade.estimated_costs == null);
        const realizedLabel = hasLegacyTrades
            ? 'Realized P&L (includes older gross trades): '
            : 'Est. realized P&L after fees and slippage: ';
        realizedPnl.textContent = realizedLabel + state.realized_pnl.toFixed(4) + ' USDT';
        openPnl.style.color = state.pnl < 0 ? '#ff6474' : '#43d99b';
        feedError.textContent = [controlError, state.error].filter(Boolean).join(' ');
        position.textContent = state.exchange_position
            ? 'BYBIT DEMO EXCHANGE: ' + state.exchange_position.side + ' ' + state.symbol
                + ' · Size ' + state.exchange_position.size + ' · Entry ' + state.exchange_position.avgPrice
                + ' · SL ' + (state.exchange_position.stopLoss || 'not confirmed')
                + ' · TP ' + (state.exchange_position.takeProfit || 'not confirmed')
            : (hasPosition
                ? (state.position.direction === 1 ? 'Long' : 'Short') + ' ' + state.symbol + ' at ' + state.position.entry + describeSource(state.position.source)
                : 'No open position.');
        manualSettings.textContent = 'Manual trades use the active settings (' + state.symbol + ', ' + state.leverage + '×).';
        tradeHistory.replaceChildren();
        if (!state.trades.length) tradeHistory.textContent = 'No closed paper trades yet.';
        for (const trade of state.trades.slice(-10).reverse()) {
            const row = document.createElement('p');
            const side = trade.direction === 1 ? 'Long' : 'Short';
            const result = trade.estimated_costs == null
                ? 'Gross P&L ' + trade.pnl.toFixed(4) + ' USDT'
                : 'Est. P&L ' + trade.pnl.toFixed(4) + ' USDT (fees and slippage '
                    + trade.estimated_costs.toFixed(4) + ' USDT)';
            row.textContent = side + ' ' + trade.symbol + ' · ' + trade.entry + ' → ' + trade.exit
                + ' · ' + result + describeSource(trade.source);
            tradeHistory.append(row);
        }
        drawChart(state.history);
    } catch {
        if (version !== refreshVersion) return;
        botStatus.textContent = 'Bot status unavailable';
        entryStatus.textContent = '';
        canOpen = false;
        canClose = false;
        openButtons.forEach(button => button.disabled = true);
        closeButton.disabled = true;
        feedError.textContent = [controlError, 'Dashboard connection unavailable.'].filter(Boolean).join(' ');
    }
}

function drawChart(history) {
    const context = chart.getContext('2d');
    context.clearRect(0, 0, chart.width, chart.height);
    if (history.length < 2) return;
    const low = Math.min(...history);
    const range = Math.max(...history) - low || 1;
    context.strokeStyle = '#43d99b';
    context.beginPath();
    history.forEach((price, index) => {
        const x = index * chart.width / (history.length - 1);
        const y = 170 - 160 * (price - low) / range;
        if (index === 0) context.moveTo(x, y);
        else context.lineTo(x, y);
    });
    context.stroke();
}

refresh();
setInterval(refresh, 3000);
</script>'''
class Handler(BaseHTTPRequestHandler):
    def auth(self):
        secret=os.environ.get('CC_DEMO_PASSWORD','')
        expected='Basic '+base64.b64encode(('admin:'+secret).encode()).decode()
        if secret and compare_digest(self.headers.get('Authorization',''),expected): return True
        self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Capital Connect"');self.end_headers();return False
    def reply(self,data,typ='application/json',status=200):
        self.send_response(status);self.send_header('Content-Type',typ);self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data.encode()) if self.command != 'HEAD' else None
    def do_HEAD(self):
        self.do_GET()
    def do_GET(self):
        path=urlsplit(self.path).path
        if path=='/health': return self.reply('{"demo":true}')
        if not self.auth(): return
        if path=='/state':
            with LOCK:
                state = dict(S, quote_fresh=has_fresh_quote(), realized_pnl=S['balance']-STARTING_BALANCE,
                             automatic_entry=automatic_entry_status(time.time()))
                if not state['quote_fresh']:
                    state['pnl'] = None
                return self.reply(json.dumps(state))
        if path=='/': return self.reply(PAGE,'text/html; charset=utf-8')
        self.reply('Not found','text/plain',404)
    def do_POST(self):
        if not self.auth(): return
        if self.path!='/control': return self.reply('Not found','text/plain',404)
        if self.headers.get_content_type() != 'application/json':
            return self.reply('Expected a JSON control request', 'text/plain', 415)
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<4096: raise ValueError()
            a=json.loads(self.rfile.read(n))
            with LOCK:
                if a['action']=='stop': save_state(dict(running=False))
                elif a['action']=='apply':
                    symbol=a['symbol']; lev=int(a['leverage'])
                    if symbol not in ('SOLUSDT','BTCUSDT','ETHUSDT','BNBUSDT') or not 1<=lev<=20: raise ValueError()
                    if (S['position'] or S.get('exchange_position')) and (symbol!=S['symbol'] or lev!=S['leverage']):
                        return self.reply('Close the open paper position before changing pair or leverage','text/plain',409)
                    previous_symbol=S['symbol']
                    save_state(dict(symbol=symbol, leverage=lev, running=False))
                    if symbol!=previous_symbol:
                        S['history']=[]; S['price']=None
                        S.pop('last_quote_at', None)
                elif a['action']=='start':
                    symbol=a['symbol']; lev=int(a['leverage'])
                    if symbol not in ('SOLUSDT','BTCUSDT','ETHUSDT','BNBUSDT') or not 1<=lev<=20: raise ValueError()
                    if (S['position'] or S.get('exchange_position')) and (symbol!=S['symbol'] or lev!=S['leverage']): return self.reply('Wait for open position to close','text/plain',409)
                    previous_symbol = S['symbol']
                    save_state(dict(symbol=symbol, leverage=lev, running=True))
                    if symbol!=previous_symbol:
                        S['history']=[];S['price']=None
                        S.pop('last_quote_at', None)
                elif a['action'] in ('long', 'short'):
                    if S['position'] or S.get('exchange_position'):
                        return self.reply('An exchange or paper position is already open; manual entry blocked', 'text/plain', 409)
                    if not has_fresh_quote():
                        return self.reply('Waiting for a fresh demo price', 'text/plain', 409)
                    if S['balance'] < 10:
                        return self.reply('Insufficient paper balance', 'text/plain', 409)
                    open_position(S['price'], 1 if a['action'] == 'long' else -1, S['leverage'])
                elif a['action'] == 'bybit_test':
                    if not os.environ.get('BYBIT_DEMO_TRADE_API_KEY') or not os.environ.get('BYBIT_DEMO_TRADE_API_SECRET'):
                        return self.reply('Separate Bybit Demo trading credentials are not configured.', 'text/plain', 409)
                    S['bybit_order_test_status'] = 'running'
                    S['bybit_order_test_message'] = 'Submitting capped SOLUSDT Demo round-trip test.'
                    try:
                        result = run_demo_roundtrip('SOLUSDT')
                        S['bybit_order_test_status'] = 'verified'
                        S['bybit_order_test_message'] = json.dumps(result, sort_keys=True)
                    except BybitDemoAPIError as error:
                        S['bybit_order_test_status'] = 'failed'
                        S['bybit_order_test_message'] = str(error)
                        return self.reply(str(error), 'text/plain', 502)
                elif a['action'] == 'close':
                    if not S['position']:
                        return self.reply('No open paper position', 'text/plain', 409)
                    if pending_close is None and not has_fresh_quote():
                        return self.reply('Waiting for a fresh demo price', 'text/plain', 409)
                    close_position(S['price'])
                else: raise ValueError()
            self.reply('{"ok":true}')
        except BybitDemoAPIError as error:
            S['bybit_order_test_status'] = 'failed'
            S['bybit_order_test_message'] = str(error)
            self.reply(str(error), 'text/plain', 502)
        except PaperStorageError as error:
            self.reply(str(error), 'text/plain', 503)
        except (KeyError, TypeError, ValueError): self.reply('Invalid request','text/plain',400)
def verify_feeds():
    for symbol in ('SOLUSDT','BTCUSDT','ETHUSDT','BNBUSDT'):
        try:
            price=fetch_ticker_price(symbol)
            print('BYBIT PUBLIC MARKET FEED VERIFIED',symbol,price,flush=True)
        except Exception as e:
            print('BYBIT PUBLIC MARKET FEED FAILED',symbol,str(e),flush=True)
if __name__=='__main__':
    database_url = os.environ.get('CC_DEMO_DATABASE_URL')
    if database_url:
        try:
            ledger = PaperLedger(database_url)
            restore_ledger(ledger)
        except Exception as error:
            raise SystemExit(f'Paper trade ledger startup failed ({type(error).__name__})') from None
    threading.Thread(target=verify_feeds,daemon=True).start()
    threading.Thread(target=bybit_demo_api_worker,daemon=True).start()
    threading.Thread(target=worker,daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','10000'))),Handler).serve_forever()
