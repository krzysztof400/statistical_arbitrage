"""Immutable instrument snapshots; fetching is explicit and never part of replay.

Source: https://bybit-exchange.github.io/docs/v5/market/instrument
"""
from datetime import datetime, timezone
import hashlib
import json
from urllib.parse import urlencode
from urllib.request import urlopen

from .parser import Instrument
from .serialization import canonical

ENDPOINT = "https://api.bybit.com/v5/market/instruments-info"


def fetch_snapshot(*, request=None):
    if request is None:
        def request(url):
            with urlopen(url, timeout=30) as response:
                return json.load(response)
    pages, cursor, seen = [], "", set()
    while True:
        query = {"category": "linear", "limit": 1000}
        if cursor:
            query["cursor"] = cursor
        page = request(ENDPOINT + "?" + urlencode(query))
        if page.get("retCode") != 0 or page["result"]["category"] != "linear":
            raise ValueError("instrument request failed")
        pages.append(page)
        cursor = page["result"].get("nextPageCursor", "")
        if not cursor:
            break
        if cursor in seen:
            raise ValueError("repeated pagination cursor")
        seen.add(cursor)
    return {"schema_version": 1, "endpoint": ENDPOINT,
            "retrieved_at": datetime.now(timezone.utc).isoformat(), "pages": pages,
            "payload_sha256": hashlib.sha256(canonical(pages)).hexdigest()}


def load_snapshot(snapshot):
    if snapshot["schema_version"] != 1 or snapshot["endpoint"] != ENDPOINT:
        raise ValueError("unsupported instrument snapshot")
    if hashlib.sha256(canonical(snapshot["pages"])).hexdigest() != snapshot["payload_sha256"]:
        raise ValueError("instrument snapshot checksum mismatch")
    instruments = {}
    for page in snapshot["pages"]:
        if page.get("retCode") != 0 or page["result"]["category"] != "linear":
            raise ValueError("invalid instrument page")
        for item in page["result"]["list"]:
            if (item["contractType"], item["quoteCoin"], item["settleCoin"]) != ("LinearPerpetual", "USDT", "USDT"):
                continue
            lots = item["lotSizeFilter"]
            # The current core has one quantity cap. Use the conservative minimum
            # of market and limit caps, preserving both originals in raw pages.
            from decimal import Decimal
            cap = min((lots["maxOrderQty"], lots["maxMktOrderQty"]), key=Decimal)
            inst = Instrument.from_strings(item["symbol"], item["priceFilter"]["tickSize"],
                                           lots["qtyStep"], min_qty=lots["minOrderQty"],
                                           min_notional=lots["minNotionalValue"], max_qty=cap)
            if inst.symbol in instruments:
                raise ValueError("duplicate instrument")
            instruments[inst.symbol] = inst
    if not instruments:
        raise ValueError("no supported instruments")
    return instruments


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output")
    args = parser.parse_args()
    snapshot = fetch_snapshot()
    load_snapshot(snapshot)
    with open(args.output, "xb") as out:
        out.write(canonical(snapshot))


if __name__ == "__main__":
    main()
