#include "public_stream.hpp"
#include "replay.hpp"
#include <catch2/catch_test_macros.hpp>
#include <catch2/matchers/catch_matchers.hpp>
#include <deque>

namespace {
using namespace arb;
using namespace arb::bybit;
using Frames = std::deque<std::optional<std::string>>;

constexpr auto ack = R"({"success":true,"ret_msg":"","req_id":"","op":"subscribe"})";
constexpr auto pong = R"({"success":true,"ret_msg":"pong","op":"ping","req_id":"book-heartbeat"})";
constexpr auto snapshot = R"({"topic":"orderbook.50.BTCUSDT","type":"snapshot","ts":1700000000001,
    "cts":1700000000000,"data":{"s":"BTCUSDT","u":50,"seq":10000000000,
    "b":[["100.25","0.015"],["100.00","0.01"]],"a":[["100.50","0.02"]]}})";
constexpr auto delta = R"({"topic":"orderbook.50.BTCUSDT","type":"delta","ts":1700000000002,
    "cts":1700000000001,"data":{"s":"BTCUSDT","u":54,"seq":10000000010,
    "b":[["100.25","0"],["100.00","0.02"]],"a":[["100.75","0.025"]]}})";
constexpr auto reset = R"({"topic":"orderbook.50.BTCUSDT","type":"snapshot","ts":1700000000003,
    "cts":1700000000002,"data":{"s":"BTCUSDT","u":1,"seq":2,
    "b":[["99.75","0.015"]],"a":[["101.00","0.02"]]}})";

struct Script {
    Frames frames;
    std::vector<Json::Value> sent;
};

class FixtureSocket : public PublicSocket {
    Script &script_;

  public:
    explicit FixtureSocket(Script &script) : script_(script) {}
    void send(const std::string &message) override { script_.sent.push_back(parse_json(message)); }
    std::optional<std::string> receive_until(Clock::time_point) override {
        if (script_.frames.empty())
            throw std::runtime_error("fixture disconnected");
        auto frame = std::move(script_.frames.front());
        script_.frames.pop_front();
        return frame;
    }
};

PublicBookResult probe(std::vector<Script> &scripts) {
    return probe_public_book("BTCUSDT", {decimal("0.25"), decimal("0.005")}, [&](unsigned attempt) {
        REQUIRE(attempt <= scripts.size());
        return std::make_unique<FixtureSocket>(scripts.at(attempt - 1));
    });
}
} // namespace

TEST_CASE("Bybit linear stream requires a snapshot, applies exact deltas and verifies pong", "[ws]") {
    constexpr auto unrelated_pong =
        R"({"success":true,"ret_msg":"pong","op":"ping","req_id":"other"})";
    std::vector<Script> scripts{{{delta, snapshot, ack, delta, std::nullopt, unrelated_pong, pong}, {}}};
    const auto result = probe(scripts);
    CHECK(result.attempts == 1);
    REQUIRE(result.view.valid);
    CHECK(result.view.bid == Level{400, 4});
    CHECK(result.view.ask == Level{402, 4});
    CHECK(result.view.time == 1700000000001000000);
    CHECK(result.update_id == 54);
    CHECK(result.sequence == 10000000010);
    CHECK(scripts[0].frames.empty());
    const auto &sent = scripts[0].sent;
    REQUIRE(sent.size() == 2);
    CHECK(sent[0] == parse_json(
        R"({"op":"subscribe","args":["orderbook.50.BTCUSDT"],"req_id":"book-subscription"})"));
    CHECK(sent[1] == parse_json(R"({"op":"ping","req_id":"book-heartbeat"})"));
}

TEST_CASE("Bybit restart snapshots replace book and ID state on the same connection", "[ws]") {
    std::vector<Script> scripts{{{ack, snapshot, delta, reset, std::nullopt, pong}, {}}};
    const auto result = probe(scripts);
    CHECK(result.attempts == 1);
    CHECK(result.update_id == 1);
    CHECK(result.sequence == 2);
    CHECK(result.view.bid == Level{399, 3});
    CHECK(result.view.ask == Level{404, 4});
}

TEST_CASE("Bybit reconnect requires a new snapshot and discards all old-session state", "[ws]") {
    const auto earlier_snapshot = R"({"topic":"orderbook.50.BTCUSDT","type":"snapshot",
        "cts":1699999999999,"data":{"s":"BTCUSDT","u":2,"seq":3,
        "b":[["99.75","0.015"]],"a":[["101.00","0.02"]]}})";
    std::vector<Script> scripts{
        {{ack, snapshot, delta}, {}},
        {{ack, delta, std::nullopt}, {}},
        {{ack, earlier_snapshot, std::nullopt, pong}, {}}
    };
    const auto result = probe(scripts);
    CHECK(result.attempts == 3);
    REQUIRE(scripts[1].sent.size() == 1);
    CHECK(scripts[0].sent[0] == scripts[1].sent[0]);
    CHECK(scripts[1].sent[0] == scripts[2].sent[0]);
    CHECK(result.update_id == 2);
    CHECK(result.sequence == 3);
    CHECK(result.view.time == 1699999999999000000);
    CHECK(result.view.bid == Level{399, 3});
    CHECK(result.view.ask == Level{404, 4});
}

TEST_CASE("Bybit public stream retries failed acknowledgments and invalid book continuity", "[ws]") {
    const auto rejected = R"({"success":false,"ret_msg":"remote error","op":"subscribe"})";
    std::vector<Script> scripts{
        {{rejected}, {}},
        {{ack, snapshot, delta, delta}, {}},
        {{ack, snapshot, std::nullopt, pong}, {}}
    };
    CHECK(probe(scripts).attempts == 3);
}

TEST_CASE("Bybit WebSocket probe exhausts retries without a heartbeat", "[ws]") {
    std::vector<Script> scripts(3, {{ack, snapshot, std::nullopt, std::nullopt}, {}});
    CHECK_THROWS_WITH(probe(scripts), "Bybit WebSocket heartbeat timed out");
    for (const auto &script : scripts)
        CHECK(script.sent.size() == 2);
}

TEST_CASE("Bybit WebSocket probes reject invalid timestamps, symbol and price grid", "[ws]") {
    auto invalid = parse_json(snapshot);
    SECTION("missing matching-engine time") { invalid.removeMember("cts"); }
    SECTION("wrong data symbol") { invalid["data"]["s"] = "ETHUSDT"; }
    SECTION("off-grid bid") { invalid["data"]["b"][0][0] = "100.21"; }
    SECTION("zero snapshot quantity") { invalid["data"]["b"][0][1] = "0"; }
    SECTION("reset delta") {
        invalid["type"] = "delta";
        invalid["data"]["u"] = 1;
    }
    std::vector<Script> scripts(3, {{ack, compact(invalid), std::nullopt, pong}, {}});
    CHECK_THROWS(probe(scripts));
    for (const auto &script : scripts)
        CHECK(script.sent.size() == 1);
}
