#include "public_stream.hpp"
#include "private_stream.hpp"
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

class FixtureSocket : public StreamSocket {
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

constexpr auto auth_ok = R"({"op":"auth","success":true,"req_id":"private-auth"})";
constexpr auto private_pong =
    R"({"op":"pong","req_id":"private-heartbeat","args":["1700000020000"]})";
constexpr auto orders = R"({"topic":"order.linear","id":"order-update","creationTime":1700000001234,
    "data":[{"category":"linear","symbol":"BTCUSDT","orderId":"order-1"}]})";
constexpr auto executions = R"({"topic":"execution.linear","id":"executions","creationTime":1700000001235,
    "data":[{"category":"linear","symbol":"BTCUSDT","execId":"trade-1"},
            {"category":"linear","symbol":"BTCUSDT","execId":"trade-2"}]})";
constexpr auto wallet = R"({"topic":"wallet","id":"wallet-update","creationTime":1700000001236,
    "data":[{"accountType":"UNIFIED","coin":[{"coin":"USDT","walletBalance":"100.0"}]}]})";

PrivateStreamResult probe_private(std::vector<Script> &scripts) {
    Integer next_time = 1700000000000;
    return probe_private_stream("test-key", "test-secret", [&](unsigned attempt) {
        REQUIRE(attempt <= scripts.size());
        return std::make_unique<FixtureSocket>(scripts.at(attempt - 1));
    }, [&] {
        const auto now = next_time;
        next_time += 1000;
        return now;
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

TEST_CASE("Bybit private WebSocket signs auth, subscribes and counts private event rows", "[private-ws]") {
    constexpr auto position = R"({"topic":"position.linear","id":"position-update","creationTime":1700000001237,
        "data":[{"category":"linear","symbol":"BTCUSDT","size":"0","side":""}]})";
    constexpr auto unrelated_auth = R"({"op":"auth","success":false,"req_id":"other"})";
    constexpr auto unrelated_pong = R"({"op":"pong","req_id":"other","args":["1700000020000"]})";
    std::vector<Script> scripts{{
        {orders, unrelated_auth, auth_ok, orders, ack, executions, wallet, std::nullopt, unrelated_pong,
         position, private_pong}, {}
    }};
    const auto result = probe_private(scripts);
    CHECK(result.attempts == 1);
    CHECK(result.rows_by_topic == std::map<std::string, std::uint64_t>{
        {"order.linear", 1}, {"execution.linear", 2}, {"position.linear", 1}, {"wallet", 1}});
    const auto &sent = scripts[0].sent;
    REQUIRE(sent.size() == 3);
    CHECK(sent[0] == parse_json(R"({"op":"auth","req_id":"private-auth",
        "args":["test-key",1700000005000,"4343ac53a3dafc0ec96562c63a7899f56be48a0e2ab052e07ae410e8f5472338"]})"));
    CHECK(sent[1] == parse_json(R"({"op":"subscribe","req_id":"private-subscription",
        "args":["order.linear","execution.linear","position.linear","wallet"]})"));
    CHECK(sent[2] == parse_json(R"({"op":"ping","req_id":"private-heartbeat"})"));
    CHECK(scripts[0].frames.empty());
}

TEST_CASE("Bybit private reconnect refreshes auth and discards prior event counts", "[private-ws]") {
    std::vector<Script> scripts{
        {{auth_ok, ack, orders, wallet}, {}},
        {{auth_ok, ack, std::nullopt, private_pong}, {}}
    };
    const auto result = probe_private(scripts);
    CHECK(result.attempts == 2);
    for (const auto &[topic, count] : result.rows_by_topic)
        CHECK(count == 0);
    const auto &sent = scripts[1].sent;
    REQUIRE(sent.size() == 3);
    CHECK(sent[0]["args"][1] == Json::Int64(1700000006000));
    CHECK(sent[0]["args"][2] == "acf2ca49b6ee2c5a638ec74b2e210f87bada6aa44db6647caf44b81f097ce299");
    CHECK(sent[1] == scripts[0].sent[1]);
}

TEST_CASE("Bybit private auth and subscription rejections stop without exposing replies", "[private-ws]") {
    Script script;
    const char *error{};
    std::size_t commands{};
    SECTION("auth rejects") {
        script.frames = {R"({"op":"auth","success":false,"ret_msg":"remote content"})"};
        error = "Bybit private WebSocket authentication rejected";
        commands = 1;
    }
    SECTION("subscribe rejects") {
        script.frames = {auth_ok, R"({"op":"subscribe","success":false,"ret_msg":"remote content"})"};
        error = "Bybit private WebSocket subscription rejected";
        commands = 2;
    }
    std::vector<Script> scripts{std::move(script)};
    CHECK_THROWS_WITH(probe_private(scripts), error);
    CHECK(scripts[0].sent.size() == commands);
}

TEST_CASE("Bybit private session exhausts its retries after timed-out or malformed replies", "[private-ws]") {
    Frames frames;
    const char *error{};
    SECTION("missing authentication acknowledgment") {
        frames = {std::nullopt};
        error = "Bybit private WebSocket authentication timed out";
    }
    SECTION("missing subscription acknowledgment") {
        frames = {auth_ok, private_pong, std::nullopt};
        error = "Bybit private WebSocket subscription timed out";
    }
    SECTION("missing heartbeat") {
        frames = {auth_ok, ack, std::nullopt, std::nullopt};
        error = "Bybit private WebSocket heartbeat timed out";
    }
    SECTION("invalid heartbeat") {
        frames = {auth_ok, ack, std::nullopt, R"({"op":"pong","args":["secret content"]})"};
        error = "invalid Bybit private WebSocket heartbeat";
    }
    SECTION("wrong category") {
        auto wrong_category = parse_json(orders);
        wrong_category["data"][0]["category"] = "spot";
        frames = {auth_ok, ack, compact(wrong_category)};
        error = "invalid Bybit private WebSocket linear event";
    }
    SECTION("invalid creation time") {
        auto wrong_time = parse_json(wallet);
        wrong_time["creationTime"] = 1700000001236.0;
        frames = {auth_ok, ack, compact(wrong_time)};
        error = "invalid Bybit private WebSocket event envelope";
    }
    std::vector<Script> scripts(3, {frames, {}});
    CHECK_THROWS_WITH(probe_private(scripts), error);
    for (const auto &script : scripts)
        CHECK_FALSE(script.sent.empty());
}

TEST_CASE("Bybit private probe rejects invalid credentials before connecting", "[private-ws]") {
    Script script;
    unsigned connections = 0;
    const auto connect = [&](unsigned) {
        ++connections;
        return std::make_unique<FixtureSocket>(script);
    };
    CHECK_THROWS_WITH(probe_private_stream("test-key\n", "test-secret", connect, [] { return 1; }),
                      "invalid Bybit credentials");
    CHECK_THROWS_WITH(probe_private_stream("test-key", "", connect, [] { return 1; }),
                      "invalid Bybit credentials");
    CHECK(connections == 0);
}
