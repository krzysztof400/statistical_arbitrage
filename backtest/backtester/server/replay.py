"""A loopback REST and WebSocket fixture for recorded Bybit linear data."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from aiohttp import WSMsgType, web

from ..core import LinearAccount
from ..data.reader import checked_replay, iter_merged_events, iter_records
from ..research.engine_replay import read_engine_instruments
from .venue import ReplayVenue

PRIVATE_TOPICS = frozenset(("order", "execution", "position", "wallet"))
PUBLIC_PREFIXES = ("orderbook.", "publicTrade.", "tickers.")
TRADE_ROUTES = ("create", "amend", "cancel", "cancel-all")
QUERY_ROUTES = ("order/realtime", "position/list", "account/wallet-balance",
                "market/instruments-info", "market/orderbook")


class ReplayServer:
    def __init__(self, venue, events, public_frames):
        self.venue = venue
        self.events = iter(checked_replay(events))
        self.frames = public_frames
        self.streams = {}
        self.lock = asyncio.Lock()
        self.closed = False

    def response(self, result, code=0, message="OK"):
        return web.json_response({"retCode": code, "retMsg": message, "result": result,
                                  "retExtInfo": {}, "time": self.venue.now_ns // 1_000_000})

    async def stream(self, request):
        private = request.path == "/v5/private"
        authorized = not private
        socket = web.WebSocketResponse(max_msg_size=65536)
        await socket.prepare(request)
        topics = set()
        self.streams[socket] = private, topics
        try:
            async for message in socket:
                if message.type != WSMsgType.TEXT:
                    continue
                try:
                    row = json.loads(message.data)
                    action = row["op"]
                    args = row.get("args", [])
                    if not isinstance(args, list):
                        raise ValueError("args must be an array")
                    if action == "auth" and private:
                        authorized = len(args) == 3
                        reply = {"op": action, "success": authorized}
                    elif action == "ping":
                        reply = {"op": "pong", "success": True}
                    elif action in ("subscribe", "unsubscribe") and authorized:
                        valid = all(self.valid_topic(topic, private) for topic in args)
                        if valid:
                            if action == "subscribe":
                                topics.update(args)
                            else:
                                topics.difference_update(args)
                        reply = {"op": action, "success": valid}
                    else:
                        reply = {"op": action, "success": False}
                    if "req_id" in row:
                        reply["req_id"] = row["req_id"]
                except (ValueError, KeyError, TypeError):
                    reply = {"success": False, "ret_msg": "invalid request"}
                await socket.send_json(reply)
        finally:
            self.streams.pop(socket, None)
        return socket

    def valid_topic(self, topic, private):
        if not isinstance(topic, str):
            return False
        if private:
            return topic in PRIVATE_TOPICS or topic.removesuffix(".linear") in PRIVATE_TOPICS
        return topic.startswith(PUBLIC_PREFIXES) and topic.rpartition(".")[2] in self.venue.account.instruments

    async def broadcast(self, topic, payload, *, private):
        for socket, (is_private, topics) in tuple(self.streams.items()):
            if is_private != private or socket.closed:
                continue
            alias = f"{topic}.linear"
            if topic not in topics and (not private or alias not in topics):
                continue
            try:
                async with asyncio.timeout(2):
                    if private:
                        await socket.send_json({**payload, "topic": topic if topic in topics else alias})
                    else:
                        await socket.send_str(payload)
            except (ConnectionError, TimeoutError):
                self.streams.pop(socket, None)
                await socket.close(drain=False)

    async def publish_private(self):
        for topic, row in self.venue.drain_private():
            await self.broadcast(topic, {"creationTime": self.venue.now_ns // 1_000_000, "data": [row]},
                                 private=True)

    async def step(self, request):
        async with self.lock:
            event = next(self.events, None)
            if event is None:
                if not self.closed:
                    self.closed = True
                    self.venue._feedback(self.venue.exchange.close(self.venue.now_ns))
                    await self.publish_private()
                return web.json_response({"done": True, "time_ns": self.venue.now_ns})
            self.venue.advance(event)
            if event.kind == "disconnected":
                for socket, (private, _) in tuple(self.streams.items()):
                    if not private:
                        await socket.close(code=1001, message=b"recorded disconnect")
            frame = self.frames.pop(event.key, None)
            if frame:
                topic, raw = frame
                await self.broadcast(topic, raw, private=False)
            await self.publish_private()
            return web.json_response({"done": False, "time_ns": event.time_ns, "kind": event.kind})

    async def trade(self, request):
        action = request.path.rsplit("/", 1)[1]
        try:
            body = await request.json()
            if body.get("category") != "linear":
                raise ValueError("category must be linear")
            async with self.lock:
                if self.closed:
                    raise ValueError("replay has finished")
                if action == "create":
                    result = self.venue.create(body)
                elif action == "cancel-all":
                    symbol = body.get("symbol")
                    if symbol and symbol not in self.venue.account.instruments:
                        raise ValueError("unknown symbol")
                    if not symbol and body.get("settleCoin") != "USDT":
                        raise ValueError("symbol or settleCoin=USDT is required")
                    result = self.venue.cancel_all(symbol)
                else:
                    result = self.venue.change(action, body)
                await self.publish_private()
                return self.response(*result)
        except (ValueError, AttributeError, KeyError, TypeError, ArithmeticError) as exc:
            return self.response({}, 10001, str(exc))

    async def query(self, request):
        query, venue = request.query, self.venue
        endpoint = request.path.removeprefix("/v5/")
        symbol = query.get("symbol")
        try:
            if query.get("category", "linear") != "linear":
                raise ValueError("category must be linear")
            if symbol and symbol not in venue.account.instruments:
                raise ValueError("unknown symbol")
            symbols = (symbol,) if symbol else sorted(venue.account.instruments)
            if endpoint == "order/realtime":
                order_id, link = query.get("orderId"), query.get("orderLinkId")
                open_only = query.get("openOnly", "0") == "0" and not (order_id or link)
                rows = (venue.order_row(update) for key, update in venue.exchange.orders.items()
                        if (not symbol or update.order.symbol == symbol)
                        and (not order_id or order_id == key) and (not link or link == venue.links[key])
                        and (not open_only or key in venue.exchange.resting))
            elif endpoint == "position/list":
                rows = map(venue.position_row, symbols)
            elif endpoint == "market/instruments-info":
                rows = map(venue.instruments_row, symbols)
            elif endpoint == "market/orderbook":
                limit = int(query.get("limit", 25))
                if not symbol or not 1 <= limit <= 500:
                    raise ValueError("symbol and valid limit required")
                return self.response(venue.book_row(symbol, limit))
            else:
                if query.get("accountType", "UNIFIED") != "UNIFIED" or query.get("coin", "USDT") != "USDT":
                    raise ValueError("only the unified USDT wallet is available")
                return self.response({"list": [venue.wallet_row()]})
            return self.response({"category": "linear", "list": list(rows), "nextPageCursor": ""})
        except (ValueError, KeyError) as exc:
            return self.response({}, 10001, str(exc))

    async def shutdown(self, app):
        for socket in tuple(self.streams):
            await socket.close(code=1001)

    def app(self):
        app = web.Application(client_max_size=65536)
        app.add_routes([web.get(path, self.stream) for path in ("/v5/public/linear", "/v5/private")])
        app.add_routes([web.post(f"/v5/order/{route}", self.trade) for route in TRADE_ROUTES])
        app.add_routes([web.get(f"/v5/{route}", self.query) for route in QUERY_ROUTES])
        app.router.add_post("/replay/step", self.step)
        app.on_shutdown.append(self.shutdown)
        return app


def recorded_public_frames(events, recordings):
    """Send an original frame once when its last normalized event is applied."""
    last = {}
    for event in events:
        if event.kind in ("book", "trade", "ticker"):
            last[event.file_order, event.line_no] = event.key
    result = {}
    for file_order, recording in enumerate(recordings):
        for line_no, (_, raw) in enumerate(iter_records(recording), 1):
            key = last.get((file_order, line_no))
            if key is not None:
                result[key] = json.loads(raw)["topic"], raw
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--initial-session")
    parser.add_argument("recordings", type=Path, nargs="+")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    instruments = read_engine_instruments(config)
    account = LinearAccount(config["initial_cash"], instruments=instruments,
                            maker_bps=config["maker_bps"], taker_bps=config["taker_bps"])
    events = tuple(iter_merged_events(args.recordings, instruments, initial_session=args.initial_session,
                                      schema_version=2, select_instruments=True))
    frames = recorded_public_frames(events, args.recordings)
    web.run_app(ReplayServer(ReplayVenue(account), events, frames).app(), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
