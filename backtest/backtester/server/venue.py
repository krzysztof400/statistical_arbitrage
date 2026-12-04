"""Bybit-shaped REST views over the shared replay exchange."""

from decimal import Decimal, localcontext
from fractions import Fraction

from ..core import Fill, Order
from ..core.valuation import MarketValuation
from ..research.runner import BacktestRunner


def wire_decimal(value):
    if value is None:
        return ""
    number = Fraction(value)
    with localcontext() as context:
        context.prec = max(34, len(str(abs(number.numerator))) + len(str(number.denominator)))
        return format(Decimal(number.numerator) / Decimal(number.denominator), "f")


class ReplayVenue(BacktestRunner):
    def __init__(self, account, **kwargs):
        super().__init__(lambda: None, account=account, **kwargs)
        self.valuation = MarketValuation(self.account, self.exchange_books, self.mark_policy,
                                         self.funding_config, self.events.push, 0)
        self.pending = []
        self.links = {}
        self.order_ids = {}
        self.next_order = self.next_execution = 0

    def _feedback(self, updates):
        self.pending.extend(updates)

    def _schedule_book(self, time_ns, book, update):
        pass

    def _schedule_trade(self, time_ns, trade):
        pass

    def advance(self, event):
        self.now_ns = event.time_ns
        self.valuation.refresh(self.now_ns)
        self._market_event(event)

    def order_fields(self, order):
        return {"category": "linear", "orderId": order.order_id,
                "orderLinkId": self.links[order.order_id], "symbol": order.symbol, "side": order.side}

    def order_row(self, update):
        order = update.order
        inst = self.account.instruments[order.symbol]
        return {**self.order_fields(order), "orderStatus": update.status,
                "price": "" if order.price is None else wire_decimal(order.price * Fraction(inst.tick_size)),
                "qty": wire_decimal(order.quantity * Fraction(inst.qty_step)),
                "cumExecQty": wire_decimal(update.filled * Fraction(inst.qty_step)),
                "leavesQty": wire_decimal(update.remaining * Fraction(inst.qty_step)),
                "orderType": "Market" if order.order_type == "Market" else "Limit",
                "timeInForce": "GTC" if order.order_type in ("Market", "Limit") else order.order_type,
                "reduceOnly": order.reduce_only, "updatedTime": str(update.time_ns // 1_000_000)}

    def drain_private(self):
        for update in self.pending:
            if isinstance(update, Fill):
                self.next_execution += 1
                order = self.exchange.orders[update.order_id].order
                inst = self.account.instruments[update.symbol]
                notional = update.price * update.quantity * inst.scale
                maker = update.liquidity == "maker"
                bps = self.account.maker_bps if maker else self.account.taker_bps
                row = {**self.order_fields(order), "execId": str(self.next_execution),
                       "execPrice": wire_decimal(update.price * Fraction(inst.tick_size)),
                       "execQty": wire_decimal(update.quantity * Fraction(inst.qty_step)),
                       "execFee": wire_decimal(notional * bps / 10_000), "isMaker": maker,
                       "execTime": str(self.now_ns // 1_000_000), "execType": "Trade"}
                yield "execution", row
                yield "position", self.position_row(update.symbol)
                yield "wallet", self.wallet_row()
            elif update.accepted:
                yield "order", self.order_row(update)
        self.pending.clear()

    def create(self, body):
        inst = self.account.instruments[body["symbol"]]
        side = body["side"]
        reduce_only = body.get("reduceOnly", False)
        if side not in ("Buy", "Sell") or type(reduce_only) is not bool:
            raise ValueError("invalid side or reduceOnly")
        order_type = body["orderType"]
        tif = body.get("timeInForce", "GTC")
        if order_type not in ("Market", "Limit") or tif not in ("GTC", "IOC", "FOK", "PostOnly"):
            raise ValueError("unsupported orderType or timeInForce")
        if order_type == "Market" and (tif not in ("GTC", "IOC") or body.get("price")):
            raise ValueError("unsupported Market price or timeInForce")
        link = body.get("orderLinkId", "")
        if not isinstance(link, str) or len(link) > 36 or link and link in self.order_ids:
            raise ValueError("invalid or duplicate orderLinkId")
        price = inst.price_to_ticks(body["price"]) if order_type == "Limit" else None
        quantity = inst.quantity_to_lots(body["qty"])
        order_id = f"sim-{self.next_order + 1}"
        order = Order(order_id, inst.symbol, side, quantity,
                      tif if order_type == "Limit" and tif != "GTC" else order_type, price, reduce_only)
        self.next_order += 1
        self.links[order_id] = link
        if link:
            self.order_ids[link] = order_id
        updates = self.exchange.place(order, self.now_ns)
        self._feedback(updates)
        return self.order_result(updates[0], order_id)

    def order_result(self, update, order_id):
        if not update.accepted:
            return {}, update.ret_code or 10001, update.reason
        return {"orderId": order_id, "orderLinkId": self.links[order_id]}, 0, "OK"

    def change(self, action, body):
        order_id = body.get("orderId") or self.order_ids.get(body.get("orderLinkId"))
        old = self.exchange.orders.get(order_id)
        if old is None or old.order.symbol != body["symbol"]:
            return {}, 110001, "order does not exist"
        if action == "cancel":
            updates = self.exchange.cancel(order_id, self.now_ns)
        else:
            inst = self.account.instruments[old.order.symbol]
            qty = inst.quantity_to_lots(body["qty"]) if "qty" in body else None
            price = inst.price_to_ticks(body["price"]) if "price" in body else None
            if qty is None and price is None:
                raise ValueError("amend requires qty or price")
            updates = self.exchange.amend(order_id, self.now_ns, quantity=qty, price=price)
        self._feedback(updates)
        return self.order_result(updates[-1], order_id)

    def cancel_all(self, symbol):
        updates = tuple(update for order_id, order in self.exchange.resting.copy().items()
                        if not symbol or order.order.symbol == symbol
                        for update in self.exchange.cancel(order_id, self.now_ns))
        self._feedback(updates)
        results = [self.order_result(update, update.order_id)[0] for update in updates if update.accepted]
        return {"list": results, "success": "1"}, 0, "OK"

    def position_row(self, symbol):
        inst = self.account.instruments[symbol]
        position = self.account.snapshot(symbol)
        price = position.average_entry
        return {"category": "linear", "symbol": symbol, "positionIdx": 0,
                "side": "Buy" if position.position > 0 else "Sell" if position.position < 0 else "",
                "size": wire_decimal(abs(position.position) * Fraction(inst.qty_step)),
                "avgPrice": "" if price is None else wire_decimal(price * Fraction(inst.tick_size)),
                "unrealisedPnl": wire_decimal(position.unrealized_pnl)}

    def wallet_row(self):
        account = self.account.snapshot()
        return {"accountType": "UNIFIED", "totalWalletBalance": wire_decimal(account.cash),
                "totalEquity": wire_decimal(account.equity),
                "coin": [{"coin": "USDT", "walletBalance": wire_decimal(account.cash),
                          "equity": wire_decimal(account.equity)}]}

    def book_row(self, symbol, limit):
        book = self.exchange_books.get(symbol)
        if book is None or not book.valid:
            raise ValueError("book has no valid snapshot")
        inst = self.account.instruments[symbol]

        def rows(side, reverse):
            return [[wire_decimal(p * Fraction(inst.tick_size)), wire_decimal(q * Fraction(inst.qty_step))]
                    for p, q in sorted(side.items(), reverse=reverse)[:limit]]

        return {"s": symbol, "b": rows(book.bids, True), "a": rows(book.asks, False),
                "u": book.last_update_id, "seq": book.last_sequence, "ts": self.now_ns // 1_000_000}

    def instruments_row(self, symbol):
        inst = self.account.instruments[symbol]
        lot = {"qtyStep": str(inst.qty_step), "minOrderQty": str(inst.min_qty),
               "minNotionalValue": str(inst.min_notional)}
        if inst.max_qty is not None:
            lot["maxOrderQty"] = str(inst.max_qty)
        return {"symbol": symbol, "quoteCoin": inst.quote_coin, "settleCoin": inst.settle_coin,
                "priceFilter": {"tickSize": str(inst.tick_size)}, "lotSizeFilter": lot}
