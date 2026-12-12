"""Explicit, capped Bybit Demo market-order round-trip test.

Only the api-demo.bybit.com host is used. This submits a tiny Demo order,
then closes the resulting position with reduceOnly=True.
"""
import time
import uuid
from decimal import Decimal, ROUND_CEILING

from bybit_demo_client import BybitDemoClient, BybitDemoAPIError


def run_demo_roundtrip(symbol="SOLUSDT", max_notional=Decimal("15")):
    client = BybitDemoClient(
        __import__("os").environ.get("BYBIT_DEMO_TRADE_API_KEY", ""),
        __import__("os").environ.get("BYBIT_DEMO_TRADE_API_SECRET", ""),
    )
    instrument = client.get_instrument(symbol)
    lot = instrument.get("lotSizeFilter", {})
    price_info = client._request("GET", "/v5/market/tickers",
                                 {"category": "linear", "symbol": symbol})
    tickers = price_info.get("list", [])
    if not tickers:
        raise BybitDemoAPIError("No Demo ticker available for the selected symbol.")
    price = Decimal(tickers[0]["lastPrice"])
    min_qty = Decimal(lot["minOrderQty"])
    step = Decimal(lot["qtyStep"])
    min_notional = Decimal(lot.get("minNotionalValue", "0") or "0")
    required_qty = max(min_qty, (min_notional / price) if min_notional else min_qty)
    qty = (required_qty / step).to_integral_value(rounding=ROUND_CEILING) * step
    notional = qty * price
    if notional > max_notional:
        raise BybitDemoAPIError(
            "Exchange minimum order size exceeds the $15 USDT Demo test cap; no order was sent."
        )

    existing = [p for p in client.get_linear_positions(symbol)
                if Decimal(p.get("size", "0") or "0") != 0]
    if existing:
        raise BybitDemoAPIError(
            "A position already exists for this symbol. Close or reconcile it before the test."
        )

    print("BYBIT_DEMO_TEST starting symbol=%s qty=%s estimated_notional_usdt=%s leverage=1x" % (symbol, format(qty, "f"), format(notional, "f")), flush=True)
    client.set_one_x_leverage(symbol)
    link = "ccdemo-" + uuid.uuid4().hex[:20]
    order = client.place_market_order(symbol, "Buy", format(qty, "f"), link)
    order_id = order.get("orderId")
    print("BYBIT_DEMO_TEST buy_submitted order_id=%s" % (order_id or "missing"), flush=True)
    position = None
    for _ in range(12):
        time.sleep(0.5)
        positions = client.get_linear_positions(symbol)
        position = next((p for p in positions
                         if Decimal(p.get("size", "0") or "0") > 0), None)
        if position:
            break
    if not position:
        raise BybitDemoAPIError(
            "Demo buy was accepted but no open position was confirmed; inspect Demo order history."
        )

    close_result = None
    close_error = None
    try:
        close_link = "ccclose-" + uuid.uuid4().hex[:18]
        print("BYBIT_DEMO_TEST position_confirmed size=%s; sending reduce-only close" % position["size"], flush=True)
        close_result = client.place_market_order(
            symbol, "Sell", position["size"], close_link, reduce_only=True
        )
        for _ in range(12):
            time.sleep(0.5)
            positions = client.get_linear_positions(symbol)
            if not any(Decimal(p.get("size", "0") or "0") != 0 for p in positions):
                print("BYBIT_DEMO_TEST round_trip_verified position_closed=true", flush=True)
                return {
                    "success": True, "symbol": symbol, "side": "Buy",
                    "quantity": format(qty, "f"), "estimated_notional_usdt": str(notional),
                    "leverage": "1x", "open_order_id": order_id,
                    "close_order_id": close_result.get("orderId"),
                    "position_closed": True,
                    "message": "Demo market buy and reduce-only close both verified."
                }
        close_error = "Close order was accepted but the position is still visible."
    except Exception as error:
        close_error = "Close attempt failed (" + type(error).__name__ + ")."

    raise BybitDemoAPIError(
        "A Demo position may still be open. " + (close_error or "Close confirmation failed.")
        + " Check Bybit Demo positions immediately."
    )
