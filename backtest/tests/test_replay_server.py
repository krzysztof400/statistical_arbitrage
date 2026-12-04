import asyncio
import gzip
import os
import socket

from aiohttp import ClientSession, TCPConnector, web

from backtester.core import LinearAccount
from backtester.data.parser import Instrument
from backtester.data.reader import iter_merged_events
from backtester.server.replay import ReplayServer, recorded_public_frames
from backtester.server.venue import ReplayVenue


def test_rest_and_websocket_share_replayed_exchange(tmp_path):
    recording = tmp_path / "test.gz"
    book = ('{"topic":"orderbook.1.AAAUSDT", "type":"snapshot","ts":10,"cts":10,'
            '"data":{"s":"AAAUSDT","u":1,"seq":1,"b":[["100","0.003"]],"a":[["100.5","0.004"]]}}')
    with gzip.open(recording, "wt") as file:
        file.write(f"10000000\t{book}\n")
    instruments = {"AAAUSDT": Instrument.from_strings("AAAUSDT", "0.5", "0.001")}
    events = tuple(iter_merged_events([recording], instruments, initial_session="fixture"))
    frames = recorded_public_frames(events, [recording])
    assert frames == {events[0].key: ("orderbook.1.AAAUSDT", book)}
    venue = ReplayVenue(LinearAccount("100", instruments=instruments))

    async def run():
        runner = web.AppRunner(ReplayServer(venue, events, frames).app(), tcp_keepalive=False)
        await runner.setup()
        loop = asyncio.get_running_loop()

        class ReplaySocket(socket.socket):
            # Exercise the actual HTTP and WebSocket framing without a listener.
            def send(self, data):
                return os.write(self.fileno(), data)

            def recv(self, size):
                return os.read(self.fileno(), size)

            def sendmsg(self, buffers):
                return os.writev(self.fileno(), buffers)

        class SocketPairConnector(TCPConnector):
            async def _create_connection(self, req, traces, timeout):
                client_socket, server_socket = socket.socketpair()
                await loop.create_connection(runner.server, sock=ReplaySocket(socket.AF_UNIX, socket.SOCK_STREAM, 0, fileno=server_socket.detach()))
                _, protocol = await loop.create_connection(self._factory, sock=ReplaySocket(socket.AF_UNIX, socket.SOCK_STREAM, 0, fileno=client_socket.detach()))
                return protocol

        try:
            async with ClientSession("http://replay", connector=SocketPairConnector()) as client:
                async with client.ws_connect("/v5/public/linear") as public, client.ws_connect("/v5/private") as private:
                    await public.send_json({"op": "subscribe", "args": ["orderbook.1.AAAUSDT"]})
                    assert (await public.receive_json())["success"]
                    await private.send_json({"op": "auth", "args": ["fixture", 0, "fixture"]})
                    assert (await private.receive_json())["success"]
                    await private.send_json({"op": "subscribe", "args": ["order", "execution.linear", "position", "wallet"]})
                    assert (await private.receive_json())["success"]
                    assert not (await (await client.post("/replay/step")).json())["done"]
                    assert (await public.receive_str()) == book

                    snapshot = await (await client.get("/v5/market/orderbook?symbol=AAAUSDT")).json()
                    assert snapshot["result"]["a"] == [["100.5", "0.004"]]
                    metadata = await (await client.get("/v5/market/instruments-info")).json()
                    assert metadata["result"]["list"][0]["priceFilter"]["tickSize"] == "0.5"

                    common = {"category": "linear", "symbol": "AAAUSDT"}
                    order = {**common, "side": "Buy", "orderType": "Limit", "price": "100.5",
                             "qty": "0.006", "timeInForce": "IOC", "orderLinkId": "fixture-order"}
                    created = await (await client.post("/v5/order/create", json=order)).json()
                    assert created["retCode"] == 0
                    messages = [await private.receive_json() for _ in range(5)]
                    assert [row["topic"] for row in messages] == ["order", "execution.linear", "position", "wallet", "order"]
                    assert messages[1]["data"][0]["execQty"] == "0.004"
                    assert messages[-1]["data"][0]["orderStatus"] == "Cancelled"
                    positions = await (await client.get("/v5/position/list")).json()
                    assert positions["result"]["list"][0]["size"] == "0.004"
                    wallet = await (await client.get("/v5/account/wallet-balance")).json()
                    assert wallet["result"]["list"][0]["coin"][0]["walletBalance"] == "100"

                    order.update(price="100", qty="0.002", timeInForce="PostOnly", orderLinkId="resting")
                    assert not (await (await client.post("/v5/order/create", json=order)).json())["retCode"]
                    assert (await private.receive_json())["data"][0]["orderStatus"] == "New"
                    change = {**common, "orderLinkId": "resting", "qty": "0.001"}
                    assert not (await (await client.post("/v5/order/amend", json=change)).json())["retCode"]
                    assert (await private.receive_json())["data"][0]["qty"] == "0.001"
                    active = await (await client.get("/v5/order/realtime")).json()
                    assert [row["orderLinkId"] for row in active["result"]["list"]] == ["resting"]
                    assert not (await (await client.post("/v5/order/cancel", json=change)).json())["retCode"]
                    assert (await private.receive_json())["data"][0]["orderStatus"] == "Cancelled"

                    order["orderLinkId"] = "cancel-all"
                    assert not (await (await client.post("/v5/order/create", json=order)).json())["retCode"]
                    assert (await private.receive_json())["data"][0]["orderStatus"] == "New"
                    assert not (await (await client.post("/v5/order/cancel-all", json=common)).json())["retCode"]
                    assert (await private.receive_json())["data"][0]["orderStatus"] == "Cancelled"
                    assert (await (await client.post("/replay/step")).json())["done"]
                    assert (await (await client.post("/v5/order/create", json=order)).json())["retCode"]

        finally:
            await runner.cleanup()

    asyncio.run(asyncio.wait_for(run(), 5))
