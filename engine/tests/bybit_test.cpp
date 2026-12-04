#include "rest.hpp"
#include <catch2/catch_test_macros.hpp>
#include <catch2/matchers/catch_matchers.hpp>

using namespace arb;
using namespace arb::bybit;

TEST_CASE("Bybit signs the exact V5 GET query and timestamp") {
    const auto headers = signed_get_headers("accountType=UNIFIED&coin=USDT", "test-key",
                                             "test-secret", 1658384314791);
    CHECK(headers == std::vector<std::string>{
        "X-BAPI-API-KEY: test-key", "X-BAPI-TIMESTAMP: 1658384314791", "X-BAPI-RECV-WINDOW: 5000",
        "X-BAPI-SIGN: 9955beddd2faecae3901a4af3082f008362523c04d5805fe50046dd5fed3e37a"});
    CHECK_THROWS(signed_get_headers("", "test-key\r\nInjected: value", "test-secret", 1));
    CHECK_THROWS(signed_get_headers("", "test-key", "", 1));
    CHECK_THROWS(signed_get_headers("", "test-key", "test-secret", 0));
    CHECK_NOTHROW(validate_symbol("1000PEPEUSDT"));
    CHECK_THROWS(validate_symbol("BTCUSDT&category=inverse"));
}

TEST_CASE("Bybit REST failures surface numeric codes without response text") {
    CHECK_THROWS_WITH(rest_result(429, "response body"), "Bybit HTTP status 429");
    CHECK_THROWS_WITH(rest_result(200, R"({"retCode":10002,"retMsg":"response body"})"), "Bybit retCode 10002");
    CHECK_THROWS_WITH(rest_result(200, "response body"), "invalid Bybit JSON response");
    CHECK_THROWS(rest_result(200, R"({"retCode":0.0,"result":{}})"));
    CHECK_THROWS(rest_result(200, R"({"retCode":0,"retCode":1,"result":{}})"));
    CHECK_THROWS(rest_result(200, R"({"retCode":0,"result":[]})"));
    auto wallet = rest_result(200, R"({"retCode":0,"result":{"list":[{"accountType":"UNIFIED","coin":[]}]}})");
    CHECK_NOTHROW(validate_unified_wallet(wallet));
    wallet["list"][0]["accountType"] = "FUND";
    CHECK_THROWS(validate_unified_wallet(wallet));
}

TEST_CASE("Bybit REST snapshots use the exact linear instrument grid") {
    auto metadata = rest_result(200, R"({
        "retCode": 0, "retMsg": "OK",
        "result": {"category":"linear","list":[{
            "symbol":"BTCUSDT","contractType":"LinearPerpetual","status":"Trading",
            "quoteCoin":"USDT","settleCoin":"USDT","priceFilter":{"tickSize":"0.25"},
            "lotSizeFilter":{"qtyStep":"0.005","minOrderQty":"0.01",
                             "maxOrderQty":"1190.000","minNotionalValue":"5"}
        }],"nextPageCursor":""}
    })");
    const auto instrument = linear_instrument(metadata, "BTCUSDT");
    CHECK(instrument.tick == decimal("0.25"));
    CHECK(instrument.lot == decimal("0.005"));
    CHECK(instrument.min_quantity == decimal("0.01"));
    CHECK(instrument.max_quantity == decimal("1190"));
    CHECK(instrument.min_notional == 5);
    CHECK_THROWS(linear_instrument(metadata, "ETHUSDT"));
    metadata["list"][0]["settleCoin"] = "USDC";
    CHECK_THROWS(linear_instrument(metadata, "BTCUSDT"));
    metadata["list"][0]["settleCoin"] = "USDT";
    metadata["list"][0]["lotSizeFilter"]["qtyStep"] = "0";
    CHECK_THROWS(linear_instrument(metadata, "BTCUSDT"));

    auto response = rest_result(200, R"({
        "retCode":0,"retMsg":"OK","result":{
            "s":"BTCUSDT","b":[["100.25","0.015"],["100.00","0.01"]],
            "a":[["100.50","0.02"]],"cts":1700000000000,"ts":1700000000001,"u":50,"seq":10000000000
        }
    })");
    const auto snapshot = orderbook_snapshot(response, "BTCUSDT", instrument);
    CHECK(snapshot.update.snapshot);
    CHECK(snapshot.update.id == 50);
    CHECK(snapshot.update.sequence == 10000000000);
    CHECK(snapshot.exchange_time_ns == 1700000000000000000);
    Book book;
    const auto view = book.apply(snapshot.update, snapshot.exchange_time_ns);
    REQUIRE(view.valid);
    CHECK(view.bid == Level{401, 3});
    CHECK(view.ask == Level{402, 4});

    CHECK_THROWS(orderbook_snapshot(response, "ETHUSDT", instrument));
    response["a"][0][0] = "100.51";
    CHECK_THROWS(orderbook_snapshot(response, "BTCUSDT", instrument));
    response["a"][0][0] = "100.00";
    const auto crossed = orderbook_snapshot(response, "BTCUSDT", instrument);
    CHECK_FALSE(book.apply(crossed.update, crossed.exchange_time_ns).valid);
    response["cts"] = Json::Int64(9223372036855);
    CHECK_THROWS(orderbook_snapshot(response, "BTCUSDT", instrument));
}
