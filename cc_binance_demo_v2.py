import math
import os, json, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hmac import compare_digest
from urllib.parse import urlsplit
from uuid import uuid4, UUID
import base64

from cc_demo_ledger import PaperLedger, PaperStateConflict
from cc_binance_demo_client import BinanceDemoClient, BinanceDemoError
from cc_binance_order_journal import BinanceOrderJournal, DuplicateOrderError
from cc_strategy import evaluate_closed_candles

LOCK=threading.RLock()
STARTING_BALANCE = 1000.
DEFAULT_STATE = dict(running=False, symbol='SOLUSDT', leverage=3, position=None, next_entry_at=0, last_signal_candle=0)
S = dict(DEFAULT_STATE, price=None, balance=STARTING_BALANCE, trades=[], error='', history=[], pnl=None, strategy_required=False, strategy_data_ready=False, strategy_signal=None)
ENTRY_INTERVAL_SECONDS=900
LOSS_COOLDOWN_SECONDS = 1800
MAX_QUOTE_AGE_SECONDS = 45
SIGNAL_SAMPLE_COUNT = 20
SIGNAL_THRESHOLD = .0015
SIGNAL_CONFIRMATION_TICKS = 3
ESTIMATED_FEE_RATE = .0005
ESTIMATED_SLIPPAGE_RATE = .0002
ledger = None
order_journal = None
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
    position = dict(entry=price, direction=direction, notional=10*leverage, peak=0., source=source,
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
                    open_position(price, direction, s['leverage'], source='automatic',
                                  signal_candle=candle_id)
                    side = 'long' if direction == 1 else 'short'
                    print(f'Automatic paper entry: {s["symbol"]} {side} at {price} '
                          f'on completed candle {candle_id}', flush=True)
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
    url = ('https://demo-fapi.binance.com/fapi/v1/klines?symbol=' + symbol
           + '&interval=5m&limit=80')
    with urllib.request.urlopen(url, timeout=10) as response:
        rows = json.load(response)
    now_ms = int(time.time() * 1000)
    candles = []
    for row in rows:
        close_time = int(row[6])
        if close_time >= now_ms:
            continue
        candles.append(dict(high=float(row[2]), low=float(row[3]),
                            close=float(row[4]), volume=float(row[5]),
                            close_time=close_time))
    return candles


def worker():
    while True:
        with LOCK:
            symbol = S['symbol']
            S['strategy_required'] = True
            S['strategy_data_ready'] = False
        try:
            with urllib.request.urlopen('https://demo-fapi.binance.com/fapi/v1/ticker/price?symbol='+symbol,timeout=10) as r:
                price = float(json.load(r)['price'])
            if not 0 < price < float('inf'):
                raise ValueError('invalid price')

            signal = None
            candle_error = None
            try:
                candles = fetch_closed_candles(symbol)
                if not candles:
                    raise ValueError('no completed candles')
                signal = evaluate_closed_candles(candles)
                signal['candle_id'] = candles[-1]['close_time']
            except Exception as error:
                candle_error = error

            with LOCK:
                if S['symbol'] == symbol:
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
                S['error'] = 'Demo market feed unavailable: ' + type(e).__name__
        time.sleep(15)
PAGE='''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>body{background:#10151d;color:#e9edf4;font:16px system-ui;margin:24px}section{background:#1b2430;padding:20px;border-radius:12px;margin:12px 0}button,select,input{padding:12px;margin:5px;background:#263443;color:white;border:1px solid #526174;border-radius:6px}button{background:#087d55}button.stop{background:#a52e40}button:disabled{opacity:.55}pre{white-space:pre-wrap}canvas{width:100%;height:180px}</style><h1>Capital Connect</h1><p>BINANCE FUTURES • PAPER DEMO • NO REAL ORDERS</p><section><select id="pair"><option>SOLUSDT</option><option>BSBUSDT</option><option>ETHUSDT</option><option>BNBUSDT</option></select><label>Leverage <input id="lev" type="number" min="1" max="20" value="3"></label><button onclick="cmd('apply')">Apply Settings</button><button onclick="cmd('start')">Start</button><button class="stop" onclick="cmd('stop')">Stop</button><p>Apply Settings saves pair and leverage without starting automatic entries. Start enables automatic entries.</p><p>1% stop loss · 4% take profit · 0.5% trailing after 1% gain</p></section><section><h2 id="bot-status" role="status">Checking bot status…</h2><p id="entry-status"></p><p>Automatic entries pause for 30 minutes after a paper loss.</p><h2 id="price"></h2><canvas id="chart" width="600" height="180"></canvas><p id="bal"></p><p id="pnl"></p><p id="realized-pnl"></p><p>Paper estimates use 0.05% fees and 0.02% slippage per side. Futures funding is excluded.</p><p id="err" role="alert"></p></section><section><h3>Position and trade history</h3><p id="position"></p><button id="open-long" onclick="cmd('long')" disabled>Open paper long</button><button id="open-short" class="stop" onclick="cmd('short')" disabled>Open paper short</button><button id="close-position" class="stop" onclick="cmd('close')" disabled>Close paper position</button><p id="manual-settings"></p><h4>Closed paper trades</h4><div id="trades"></div></section><script>
const pair = document.getElementById('pair');
const leverage = document.getElementById('lev');
const botStatus = document.getElementById('bot-status');
const entryStatus = document.getElementById('entry-status');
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
    botStatus.textContent = {apply: 'Saving settings…', start: 'Starting…', stop: 'Stopping…', close: 'Closing paper position…', long: 'Opening paper position…', short: 'Opening paper position…'}[action];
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
        case 'position_open': return 'Paper position open.';
        case 'waiting_for_price': return 'Waiting for a fresh demo price.';
        case 'waiting_for_candles': return 'Waiting for completed 5-minute Binance Futures candles.';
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
        hasPosition = Boolean(state.position);
        canOpen = !hasPosition && state.quote_fresh && state.balance >= 10;
        canClose = hasPosition && state.quote_fresh;
        closeButton.disabled = !canClose;
        openButtons.forEach(button => button.disabled = !canOpen);
        if (!loadedSettings) {
            pair.value = state.symbol;
            leverage.value = state.leverage;
            loadedSettings = true;
        }
        entryStatus.textContent = describeEntry(state.automatic_entry);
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
        position.textContent = hasPosition
            ? (state.position.direction === 1 ? 'Long' : 'Short') + ' ' + state.symbol + ' at ' + state.position.entry + describeSource(state.position.source)
            : 'No open paper position.';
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
        if path=='/binance-demo/account':
            try:
                account = BinanceDemoClient().account()
                assets = [dict(asset=a.get('asset'), walletBalance=a.get('walletBalance'),
                               availableBalance=a.get('availableBalance'))
                          for a in account.get('assets', []) if a.get('asset') == 'USDT']
                return self.reply(json.dumps(dict(connected=True, canTrade=account.get('canTrade'),
                                                  assets=assets)))
            except BinanceDemoError as error:
                return self.reply(json.dumps(dict(connected=False, error=str(error))), status=502)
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
        if self.path == '/binance-demo/reconcile':
            if self.headers.get_content_type() != 'application/json':
                return self.reply('Expected a JSON reconciliation request', 'text/plain', 415)
            try:
                n=int(self.headers.get('Content-Length','0'))
                if not 0<n<4096: raise ValueError()
                request=json.loads(self.rfile.read(n))
                request_id=str(UUID(str(request['request_id'])))
                if order_journal is None:
                    return self.reply('Durable order journal is unavailable.', 'text/plain', 503)
                record=order_journal.get(request_id)
                if record is None:
                    return self.reply('Order request was not found.', 'text/plain', 404)
                verification=BinanceDemoClient().verify_flat_and_no_open_orders(record['symbol'])
                order_journal.resolve(request_id)
                return self.reply(json.dumps(dict(ok=True, reconciled=True,
                    request_id=request_id, verification=verification)))
            except BinanceDemoError as error:
                return self.reply(json.dumps(dict(ok=False, reconciled=False,
                    error=str(error))), status=409)
            except (KeyError, TypeError, ValueError):
                return self.reply('Invalid reconciliation request; request_id must be a UUID',
                                  'text/plain', 400)
            except Exception:
                return self.reply('Reconciliation could not be completed; order remains locked.',
                                  'text/plain', 503)
        if self.path == '/binance-demo/open-protected':
            if os.environ.get('CC_BINANCE_DEMO_ORDERS_ENABLED', '').lower() != 'true':
                return self.reply('{"ok":false,"demo":true,"error":"Binance Demo order entry is disabled until separately approved."}', status=403)
            if self.headers.get_content_type() != 'application/json':
                return self.reply('Expected a JSON demo-order request', 'text/plain', 415)
            request_id = None
            try:
                n=int(self.headers.get('Content-Length','0'))
                if not 0<n<4096: raise ValueError()
                request=json.loads(self.rfile.read(n))
                request_id=str(UUID(str(request['request_id'])))
                symbol=request['symbol']
                direction=request['direction']
                notional=float(request.get('notional', 10))
                leverage=int(request.get('leverage', 3))
                if symbol not in ('SOLUSDT','BSBUSDT') or direction not in ('LONG','SHORT'):
                    raise ValueError()
                if order_journal is None:
                    return self.reply('Durable order journal is unavailable; Binance Demo order entry is blocked.',
                                      'text/plain', 503)
                if not order_journal.claim_one_time_test():
                    return self.reply(json.dumps(dict(
                        ok=False, demo=True, one_time_limit_reached=True,
                        error='The single protected Binance Demo test allowance has already been consumed.'
                    )), status=409)
                reservation=order_journal.reserve(request_id, symbol, {
                    'symbol':symbol, 'direction':direction, 'notional':notional,
                    'leverage':leverage, 'stop_loss_pct':0.01, 'take_profit_pct':0.04
                })
                if not reservation['created']:
                    return self.reply(json.dumps(dict(
                        ok=False, demo=True, duplicate=True, request_id=request_id,
                        status=reservation['status'],
                        error='This request was already recorded. It will not be submitted again.'
                    )), status=409)
                order_journal.set_status(request_id, 'SUBMITTING')
                try:
                    result=BinanceDemoClient().place_protected_demo_market_order(
                        symbol, direction, notional, leverage, 0.01, 0.04)
                    order_journal.set_status(request_id, 'PROTECTED', result=result)
                    return self.reply(json.dumps(dict(ok=True, demo=True,
                        request_id=request_id, status='PROTECTED', result=result)))
                except Exception as error:
                    # Never retry automatically: the exchange may have accepted an entry
                    # before a network timeout or a protective-order failure.
                    order_journal.set_status(request_id, 'UNKNOWN', error=type(error).__name__)
                    return self.reply(json.dumps(dict(ok=False, demo=True,
                        request_id=request_id, status='UNKNOWN',
                        error='Submission outcome is uncertain. Do not retry; reconcile Binance Demo first.')),
                        status=502)
            except DuplicateOrderError as error:
                return self.reply(json.dumps(dict(ok=False, demo=True, duplicate=True,
                    error=str(error))), status=409)
            except (KeyError, TypeError, ValueError):
                return self.reply('Invalid protected demo-order request; request_id must be a UUID',
                                  'text/plain', 400)
            except Exception as error:
                return self.reply(json.dumps(dict(ok=False, demo=True,
                    error='Order journal unavailable; no order was submitted.')), status=503)
        if self.path == '/binance-demo/test-order':
            if self.headers.get_content_type() != 'application/json':
                return self.reply('Expected a JSON test-order request', 'text/plain', 415)
            try:
                n=int(self.headers.get('Content-Length','0'))
                if not 0<n<4096: raise ValueError()
                request=json.loads(self.rfile.read(n))
                result=BinanceDemoClient().test_order(request['symbol'], request['side'], request['quantity'])
                return self.reply(json.dumps(dict(ok=True, validated=True,
                    message='Binance accepted the test-order validation; no order was executed.',
                    response=result)))
            except BinanceDemoError as error:
                return self.reply(json.dumps(dict(ok=False, error=str(error))), status=502)
            except (KeyError, TypeError, ValueError):
                return self.reply('Invalid test-order request', 'text/plain', 400)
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
                    if symbol not in ('SOLUSDT','BSBUSDT','ETHUSDT','BNBUSDT') or not 1<=lev<=20: raise ValueError()
                    if S['position'] and (symbol!=S['symbol'] or lev!=S['leverage']):
                        return self.reply('Close the open paper position before changing pair or leverage','text/plain',409)
                    previous_symbol=S['symbol']
                    save_state(dict(symbol=symbol, leverage=lev, running=False))
                    if symbol!=previous_symbol:
                        S['history']=[]; S['price']=None
                        S.pop('last_quote_at', None)
                elif a['action']=='start':
                    symbol=a['symbol']; lev=int(a['leverage'])
                    if symbol not in ('SOLUSDT','BSBUSDT','ETHUSDT','BNBUSDT') or not 1<=lev<=20: raise ValueError()
                    if S['position'] and (symbol!=S['symbol'] or lev!=S['leverage']): return self.reply('Wait for open position to close','text/plain',409)
                    previous_symbol = S['symbol']
                    save_state(dict(symbol=symbol, leverage=lev, running=True))
                    if symbol!=previous_symbol:
                        S['history']=[];S['price']=None
                        S.pop('last_quote_at', None)
                elif a['action'] in ('long', 'short'):
                    if S['position']:
                        return self.reply('Close the existing paper position first', 'text/plain', 409)
                    if not has_fresh_quote():
                        return self.reply('Waiting for a fresh demo price', 'text/plain', 409)
                    if S['balance'] < 10:
                        return self.reply('Insufficient paper balance', 'text/plain', 409)
                    open_position(S['price'], 1 if a['action'] == 'long' else -1, S['leverage'])
                elif a['action'] == 'close':
                    if not S['position']:
                        return self.reply('No open paper position', 'text/plain', 409)
                    if pending_close is None and not has_fresh_quote():
                        return self.reply('Waiting for a fresh demo price', 'text/plain', 409)
                    close_position(S['price'])
                else: raise ValueError()
            self.reply('{"ok":true}')
        except PaperStorageError as error:
            self.reply(str(error), 'text/plain', 503)
        except (KeyError, TypeError, ValueError): self.reply('Invalid request','text/plain',400)
def verify_feeds():
    for symbol in ('BSBUSDT','SOLUSDT','ETHUSDT','BNBUSDT'):
        try:
            with urllib.request.urlopen('https://demo-fapi.binance.com/fapi/v1/ticker/price?symbol='+symbol,timeout=10) as r:
                data=json.load(r)
            price=float(data['price'])
            if data.get('symbol')!=symbol or not 0<price<float('inf'): raise ValueError('invalid response')
            print('DEMO FEED VERIFIED',symbol,price,flush=True)
        except Exception as e:
            print('DEMO FEED FAILED',symbol,str(e),flush=True)
if __name__=='__main__':
    database_url = os.environ.get('CC_DEMO_DATABASE_URL')
    if database_url:
        try:
            ledger = PaperLedger(database_url)
            restore_ledger(ledger)
            order_journal = BinanceOrderJournal(database_url)
            order_journal.initialize()
        except Exception as error:
            raise SystemExit(f'Paper trade ledger startup failed ({type(error).__name__})') from None
    threading.Thread(target=verify_feeds,daemon=True).start()
    threading.Thread(target=worker,daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','10000'))),Handler).serve_forever()
