#include "order_transport.hpp"
#include <catch2/catch_test_macros.hpp>

using namespace arb;
using namespace arb::bybit;
namespace {
struct Quiet : Strategy {
    std::optional<Intent> on_book(const std::string &, BookView) override { return {}; }
};
struct Fixture {
    std::vector<std::string> paths, headers, bodies;
    HttpReply reply{200, R"({"retCode":0,"result":{"orderId":"exchange-1","orderLinkId":"client-1"}})"};
    bool lose_reply{};
    Execution owner{Portfolio({{"BTCUSDT", {decimal("0.25"), decimal("0.005")}}}, 1000, 0, 0),
                    {10, 20, 10, 100, 500, 900, 100, 1}};
    Intent buy{"client-1", "BTCUSDT", Side::Buy, 402, 3};
    Quiet strategy;
    OrderTransport transport{"test-key", "test-secret", [this](const auto &path, const auto &h, const auto &body) {
        paths.push_back(path);
        headers = h;
        bodies.push_back(body);
        if (lose_reply)
            throw std::runtime_error("timeout");
        return reply;
    }, [] { return 1700000000000; }};
    Session session{owner, strategy, transport};

    Fixture() {
        REQUIRE(owner.reconcile({1000, {{"BTCUSDT", {}}}, {}}));
        session.handle(Market{"BTCUSDT", {1, 1, true, {{401, 3}}, {{402, 3}}}, 10});
    }
    void submit() { session.handle(CreateRequest{buy, 10}); }
    const Order &order() const { return owner.orders().at(buy.id); }
};
} // namespace

TEST_CASE("Bybit signs and sends exact create, amend and cancel bytes through the engine", "[order-rest]") {
    Fixture f;
    f.submit();
    REQUIRE(f.paths == std::vector<std::string>{"/v5/order/create"});
    CHECK(f.bodies.back() == R"({"category":"linear","orderLinkId":"client-1","orderType":"Limit","positionIdx":0,"price":"100.5","qty":"0.015","reduceOnly":false,"side":"Buy","symbol":"BTCUSDT","timeInForce":"IOC"})");
    CHECK(f.headers == std::vector<std::string>{"X-BAPI-API-KEY: test-key", "X-BAPI-TIMESTAMP: 1700000000000",
          "X-BAPI-RECV-WINDOW: 5000", "X-BAPI-SIGN: 05e0102e939cbb6c992560a34c8dc5cda7e800ef4f9e077ecc21d6b957eb1285",
          "Content-Type: application/json"});
    CHECK(f.order().state == State::PendingSubmit);
    CHECK(f.owner.counters().fills == 0);
    f.session.handle(OrderReport{"client-1", State::New, 0});
    f.session.handle(AmendRequest{"client-1", 401, 2, 11});
    REQUIRE(f.paths.back() == "/v5/order/amend");
    CHECK(f.bodies.back() == R"({"category":"linear","orderLinkId":"client-1","price":"100.25","qty":"0.01","symbol":"BTCUSDT"})");
    REQUIRE(f.order().amendment.has_value());
    CHECK(f.order().intent.lots == 3);
    f.session.handle(AmendAck{"client-1", f.order().command_sequence, true});
    f.session.handle(CancelRequest{"client-1", 12});
    REQUIRE(f.paths.back() == "/v5/order/cancel");
    CHECK(f.bodies.back() == R"({"category":"linear","orderLinkId":"client-1","symbol":"BTCUSDT"})");
    CHECK(f.order().cancel_pending);
    CHECK(f.order().state == State::New);
    f.session.handle(OrderReport{"client-1", State::Cancelled, 0});
    CHECK(f.order().state == State::Cancelled);
}

TEST_CASE("Bybit leaves uncertain creates for reconciliation and sends only once", "[order-rest]") {
    Fixture f;
    SECTION("lost reply") { f.lose_reply = true; }
    SECTION("duplicate link ID") { f.reply.body = R"({"retCode":110072,"result":{}})"; }
    SECTION("remote timeout") { f.reply.body = R"({"retCode":10000,"result":{}})"; }
    SECTION("HTTP failure") { f.reply.status = 503; }
    SECTION("invalid envelope") { f.reply.body = "broken"; }
    SECTION("wrong link") { f.reply.body = R"({"retCode":0,"result":{"orderId":"x","orderLinkId":"other"}})"; }
    f.submit();
    CHECK(f.order().state == State::Unknown);
    CHECK(f.owner.health() == Health::Degraded);
    f.submit();
    CHECK(f.paths.size() == 1);
}

TEST_CASE("Bybit propagates definite refusals to the command owner", "[order-rest]") {
    Fixture f;
    SECTION("insufficient funds") {
        f.reply.body = R"({"retCode":110007,"result":{}})";
        f.submit();
        CHECK(f.order().state == State::Rejected);
    }
    SECTION("invalid client ID is rejected locally") {
        f.buy.id = "bad/id";
        f.submit();
        CHECK(f.paths.empty());
        CHECK(f.order().state == State::Rejected);
    }
    SECTION("amend and cancel rejected") {
        f.submit();
        f.session.handle(OrderReport{"client-1", State::New, 0});
        f.reply.body = R"({"retCode":10001,"result":{}})";
        f.session.handle(AmendRequest{"client-1", 401, 2, 11});
        CHECK_FALSE(f.order().amendment);
        CHECK(f.order().intent.lots == 3);
        f.session.handle(CancelRequest{"client-1", 12});
        CHECK_FALSE(f.order().cancel_pending);
        CHECK(f.order().state == State::New);
        CHECK(f.paths.size() == 3);
    }
    CHECK(f.owner.health() == Health::Ready);
}

TEST_CASE("Bybit scopes cancel-all to a configured symbol and requires reconciliation", "[order-rest]") {
    Fixture f;
    CHECK_THROWS(f.transport.cancel_all("", f.owner));
    CHECK_THROWS(f.transport.cancel_all("OTHER", f.owner));
    REQUIRE(f.paths.empty());
    f.submit();
    SECTION("asynchronous acceptance") {
        f.reply.body = R"({"retCode":0,"result":{"success":"1","list":[]}})";
        f.transport.cancel_all("BTCUSDT", f.owner);
    }
    SECTION("lost cancel-all reply") {
        f.lose_reply = true;
        CHECK_THROWS(f.transport.cancel_all("BTCUSDT", f.owner));
    }
    REQUIRE(f.paths.size() == 2);
    CHECK(f.paths.back() == "/v5/order/cancel-all");
    CHECK(f.bodies.back() == R"({"category":"linear","symbol":"BTCUSDT"})");
    CHECK_FALSE(terminal(f.order().state));
    CHECK(f.owner.health() == Health::Degraded);
}

TEST_CASE("Bybit preserves the reduce-only sell leg on the wire", "[order-rest]") {
    Fixture f;
    f.submit();
    f.session.handle(Fill{"fill-1", "client-1", 402, 3, false});
    REQUIRE(f.order().state == State::Filled);
    f.buy = {"exit-1", "BTCUSDT", Side::Sell, 401, 3, true};
    f.reply.body = R"({"retCode":0,"result":{"orderId":"exchange-2","orderLinkId":"exit-1"}})";
    f.submit();
    REQUIRE(f.paths.size() == 2);
    const auto body = parse_json(f.bodies.back());
    CHECK(body["side"] == "Sell");
    CHECK(body["reduceOnly"] == true);
    CHECK(f.order().state == State::PendingSubmit);
}

TEST_CASE("Bybit treats a missing remote order during amend or cancel as uncertain", "[order-rest]") {
    Fixture f;
    f.submit();
    f.session.handle(OrderReport{"client-1", State::New, 0});
    f.reply.body = R"({"retCode":110001,"result":{}})";
    SECTION("amend") { f.session.handle(AmendRequest{"client-1", 401, 2, 11}); }
    SECTION("cancel") { f.session.handle(CancelRequest{"client-1", 11}); }
    CHECK(f.paths.size() == 2);
    CHECK(f.order().state == State::Unknown);
    CHECK(f.owner.health() == Health::Degraded);
}
