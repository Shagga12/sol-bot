"""Automatic strategy-signal execution on isolated Bybit Demo only."""
import os
import time
import uuid
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from bybit_demo_client import BybitDemoClient, BybitDemoAPIError


def execute_strategy_signal(symbol, direction, leverage, margin_usdt=Decimal("10")):
    key = os.environ.get("BYBIT_DEMO_TRADE_API_KEY", "")
    secret = os.environ.get("BYBIT_DEMO_TRADE_API_SECRET", "")
    client = BybitDemoClient(key, secret)
    if direction not in (-1, 1):
        raise BybitDemoAPIError("Invalid strategy direction.")
    leverage = int(leverage)
    if not 1 <= leverage <= 5:
        raise BybitDemoAPIError("Demo auto execution is capped at 5x leverage.")
    # Refuse to touch any pre-existing position, including one opened manually.
    existing = [p for p in client.get_linear_positions(symbol)
                if Decimal(p.get("size", "0") or "0") != 0]
    if existing:
        raise BybitDemoAPIError("Existing exchange position detected; automatic entry blocked.")
    instrument = client.get_instrument(symbol)
    ticker = client.get_tickers(symbol)
    price = Decimal(ticker["lastPrice"])
    lot = instrument.get("lotSizeFilter", {})
    step = Decimal(lot["qtyStep"])
    min_qty = Decimal(lot["minOrderQty"])
    min_notional = Decimal(lot.get("minNotionalValue", "0") or "0")
    target_notional = margin_usdt * Decimal(leverage)
    if min_notional and target_notional < min_notional:
        raise BybitDemoAPIError("Configured Demo order budget is below exchange minimum notional.")
    qty = (target_notional / price / step).to_integral_value(rounding=ROUND_DOWN) * step
    if qty < min_qty:
        qty = (min_qty / step).to_integral_value(rounding=ROUND_UP) * step
    if qty * price > target_notional * Decimal("1.02"):
        raise BybitDemoAPIError("Exchange minimum quantity exceeds the configured Demo risk budget.")
    client.set_leverage(symbol, leverage)
    side = "Buy" if direction == 1 else "Sell"
    close_side = "Sell" if direction == 1 else "Buy"
    link = "ccauto-" + uuid.uuid4().hex[:20]
    order = client.place_market_order(symbol, side, format(qty, "f"), link)
    order_id = order.get("orderId")
    position = None
    for _ in range(20):
        time.sleep(0.5)
        rows = client.get_linear_positions(symbol)
        position = next((p for p in rows
                         if Decimal(p.get("size", "0") or "0") != 0), None)
        if position:
            break
    if not position:
        raise BybitDemoAPIError("Entry order sent but exchange position fill was not confirmed.")
    try:
        entry = Decimal(position.get("avgPrice") or ticker["lastPrice"])
        tick = Decimal(instrument.get("priceFilter", {}).get("tickSize", "0.01"))
        raw_sl = entry * (Decimal("0.99") if direction == 1 else Decimal("1.01"))
        raw_tp = entry * (Decimal("1.04") if direction == 1 else Decimal("0.96"))
        sl_round = ROUND_DOWN if direction == 1 else ROUND_UP
        tp_round = ROUND_UP if direction == 1 else ROUND_DOWN
        stop_loss = (raw_sl / tick).to_integral_value(rounding=sl_round) * tick
        take_profit = (raw_tp / tick).to_integral_value(rounding=tp_round) * tick
        client.set_trading_stop(symbol, take_profit, stop_loss)
        protected = False
        for _ in range(10):
            time.sleep(0.4)
            rows = client.get_linear_positions(symbol)
            current = next((p for p in rows
                            if Decimal(p.get("size", "0") or "0") != 0), None)
            if current and Decimal(current.get("stopLoss", "0") or "0") > 0 and Decimal(current.get("takeProfit", "0") or "0") > 0:
                position = current
                protected = True
                break
        if not protected:
            raise BybitDemoAPIError("Exchange did not confirm both stop-loss and take-profit.")
    except Exception as error:
        # Fail closed: attempt to flatten the newly opened Demo position.
        try:
            client.close_position_reduce_only(
                symbol, close_side, position["size"], "ccfail-" + uuid.uuid4().hex[:18])
        except Exception:
            raise BybitDemoAPIError("CRITICAL: Demo position opened but protection failed and emergency close failed; inspect Bybit Demo immediately.") from None
        raise BybitDemoAPIError("Demo position was closed because exchange protection could not be verified.") from None
    return {
        "symbol": symbol, "direction": direction, "quantity": position["size"],
        "entry_price": position.get("avgPrice"), "leverage": leverage,
        "stop_loss": position.get("stopLoss"), "take_profit": position.get("takeProfit"),
        "order_id": order_id, "position_confirmed": True, "protection_verified": True
    }
