#include "paper.hpp"
#include <catch2/catch_test_macros.hpp>
#include <fstream>
#include <latch>
#include <unistd.h>

using namespace arb;
namespace {
Portfolio funds() { return Portfolio({{"A", {1, 1}}, {"B", {1, 1}}}, 1000, 0, 10); }
Limits limits() { return {5, 6, 10, 100, 500, 900, 100, 1}; }
Intent buy(std::string id = "o", Integer qty = 4) { return {std::move(id), "A", Side::Buy, 10, qty}; }
AccountSnapshot remote() { return {1000, {{"A", {}}, {"B", {}}}, {}}; }
void books(Execution &e, Integer t = 10) {
    for (auto s : {"A", "B"})
        e.book(s, {{9, 5}, {10, 5}, t, true});
}
void ready(Execution &e) {
    REQUIRE(e.reconcile(remote()));
    books(e);
}
Market snapshot(std::string symbol) { return {std::move(symbol), {1, 1, true, {{9, 5}}, {{10, 5}}}, 10}; }
struct Quiet : Strategy {
    std::optional<Intent> on_book(const std::string &, BookView) override { return {}; }
};
struct Recording : Transport {
    int sent{}, cancelled{}, amended{};
    bool timeout{};
    void send(const Intent &i, BookView, Execution &e) override {
        ++sent;
        if (timeout)
            throw std::runtime_error("lost reply");
        e.update(i.id, State::New, 0);
    }
    void cancel(const std::string &, Execution &) override { ++cancelled; }
    void amend(const Intent &, Execution &) override { ++amended; }
};
struct Temp {
    std::filesystem::path dir;
    Temp() {
        std::string path = (std::filesystem::temp_directory_path() / "arb-execution-XXXXXX").string();
        if (!mkdtemp(path.data()))
            throw std::runtime_error("mkdtemp");
        dir = path;
    }
    ~Temp() { std::filesystem::remove_all(dir); }
};
} // namespace
TEST_CASE("Authoritative checks cover both books, opposing reservations, stale data and kill",
          "[execution]") {
    Execution e(funds(), limits());
    REQUIRE_FALSE(e.submit(buy(), 10).accepted);
    REQUIRE(e.reconcile(remote()));
    e.book("A", {{9, 1}, {10, 1}, 10, true});
    REQUIRE_FALSE(e.submit(buy(), 10).accepted);
    books(e);
    REQUIRE(e.submit(buy(), 10).accepted);
    REQUIRE(e.submit(buy("overlap"), 10).reason == "position_limit");
    REQUIRE(e.submit(buy(), 10).reason == "duplicate_order_id");
    REQUIRE(e.submit(buy("stale", 1), 21).reason == "invalid_or_stale_book");
    books(e, 21);
    REQUIRE(e.submit(buy("past", 1), 20).reason == "clock_regression");
    e.update("o", State::New, 0);
    REQUIRE(e.cancel("o", 21).accepted);
    REQUIRE(e.submit(buy("still-reserved"), 21).reason == "position_limit");
    e.fill({"f", "o", 10, 2, false});
    e.fill({"f", "o", 10, 2, false});
    REQUIRE(e.counters().duplicates == 1);
    REQUIRE(e.portfolio().position("A").lots == 2);
    e.update("o", State::Cancelled, 2);
    auto reduce = buy("reduce", 2);
    reduce.side = Side::Sell;
    reduce.reduce_only = true;
    REQUIRE(e.submit(reduce, 21).accepted);
    reduce.id = "double-reduce";
    REQUIRE(e.submit(reduce, 21).reason == "reduce_only");
    e.kill();
    REQUIRE_FALSE(e.submit(buy("halt", 1), 21).accepted);
    REQUIRE_FALSE(e.reconcile(remote()));
}
TEST_CASE("Cross-symbol gross, margin, fee, request rate and loss boundaries", "[execution]") {
    auto l = limits();
    SECTION("gross includes both pending legs") {
        l.max_gross = 70;
        Execution e(funds(), l);
        ready(e);
        REQUIRE(e.submit(buy(), 10).accepted);
        auto b = buy("leg2");
        b.symbol = "B";
        REQUIRE(e.submit(b, 10).reason == "gross_or_margin_limit");
    }
    SECTION("fee reserve affects available margin") {
        Execution e(Portfolio({{"A", {1, 1}}, {"B", {1, 1}}}, 40, 0, 10), l);
        auto snap = remote();
        snap.cash = 40;
        REQUIRE(e.reconcile(snap));
        books(e);
        REQUIRE(e.submit(buy(), 10).reason == "gross_or_margin_limit");
    }
    SECTION("rate window includes accepted modifications") {
        l.requests_per_second = 1;
        Execution e(funds(), l);
        ready(e);
        REQUIRE(e.submit(buy(), 10).accepted);
        e.update("o", State::New, 0);
        REQUIRE(e.cancel("o", 10).reason == "rate_limit");
        REQUIRE(e.cancel("o", 1000000010).accepted);
    }
    SECTION("loss includes fees and mark changes") {
        l.max_loss = 1;
        Execution e(funds(), l);
        ready(e);
        REQUIRE(e.submit(buy(), 10).accepted);
        e.fill({"f", "o", 10, 4, false});
        REQUIRE(e.submit(buy("loss", 1), 10).reason == "loss_limit");
    }
}
TEST_CASE("Private feedback is idempotent, late acks do not roll state back", "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    REQUIRE(e.submit(buy(), 10).accepted);
    e.fill({"f", "o", 10, 1, false});
    e.update("o", State::New, 0);
    REQUIRE(e.orders().at("o").state == State::Partial);
    e.fill({"f", "o", 10, 1, false});
    REQUIRE(e.health() == Health::Ready);
    SECTION("contradictory fill quarantines execution") {
        e.fill({"f", "o", 9, 1, false});
        REQUIRE(e.reason() == "conflicting_execution");
        REQUIRE(e.portfolio().position("A").lots == 1);
    }
    SECTION("cancel report ahead of executions retains outstanding reservation") {
        e.update("o", State::Cancelled, 2);
        REQUIRE(e.health() == Health::Degraded);
        REQUIRE(e.orders().at("o").state == State::Partial);
        e.fill({"f2", "o", 10, 1, false});
        auto snap = remote();
        snap.cash = e.portfolio().cash();
        snap.positions["A"] = {2, 20};
        snap.command_fence = 1;
        snap.orders["o"] = {buy(), State::Cancelled, 2};
        REQUIRE(e.reconcile(snap));
        REQUIRE(e.orders().at("o").state == State::Cancelled);
        REQUIRE_FALSE(e.submit(buy("new", 1), 10).accepted);
    }
}
TEST_CASE("Create timeout requires explicit authoritative outcome even after reconnect", "[execution]") {
    Execution e(funds(), limits());
    Quiet strategy;
    Recording transport;
    transport.timeout = true;
    Session session(e, strategy, transport);
    session.handle(std::make_unique<AccountSnapshot>(remote()));
    session.handle(snapshot("A"));
    session.handle(snapshot("B"));
    session.handle(CreateRequest{buy(), 10});
    REQUIRE(e.health() == Health::Degraded);
    REQUIRE(e.orders().at("o").state == State::Unknown);
    REQUIRE_FALSE(e.reconcile(remote()));
    session.handle(CreateRequest{buy(), 10});
    REQUIRE(transport.sent == 1);
    auto snap = remote();
    snap.command_fence = 1;
    snap.orders["o"] = {buy(), State::New, 0};
    session.handle(std::make_unique<AccountSnapshot>(snap));
    REQUIRE(e.health() == Health::Ready);
    session.handle(CreateRequest{buy("no-books", 1), 10});
    REQUIRE(transport.sent == 1);
    Market delta{"A", {2, 2, false, {}, {{10, 2}}}, 11};
    session.handle(std::move(delta));
    session.handle(snapshot("B"));
    session.handle(CreateRequest{buy("needs-snapshot", 1), 11});
    REQUIRE(transport.sent == 1);
    auto fresh_snapshot = snapshot("A");
    fresh_snapshot.time = 11;
    session.handle(std::move(fresh_snapshot));
    session.handle(AmendRequest{"o", 10, 3, 11});
    REQUIRE(transport.amended == 1);
    session.handle(AmendAck{"o", 2, true});
    REQUIRE(e.orders().at("o").intent.lots == 3);
    session.handle(CancelRequest{"o", 11});
    REQUIRE(transport.cancelled == 1);
    session.handle(Fill{"f", "o", 10, 1, false});
    session.handle(OrderReport{"o", State::Cancelled, 1});
    REQUIRE(e.orders().at("o").state == State::Cancelled);
}
TEST_CASE("Pending replacement reserves both possible outcomes across a racing fill", "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    REQUIRE(e.submit(buy("o", 2), 10).accepted);
    e.update("o", State::New, 0);
    REQUIRE(e.amend("o", 11, 5, 10).accepted);
    REQUIRE(e.submit(buy("overlap", 2), 10).reason == "position_limit");
    e.fill({"raced", "o", 11, 3, false});
    REQUIRE(e.health() == Health::Degraded);
    REQUIRE(e.portfolio().position("A").lots == 3);
    auto snap = remote();
    snap.cash = e.portfolio().cash();
    snap.positions["A"] = {3, 33};
    snap.command_fence = 2;
    auto replacement = buy("o", 5);
    replacement.price = 11;
    snap.orders["o"] = {replacement, State::Partial, 3};
    REQUIRE(e.reconcile(snap));
    REQUIRE(e.orders().at("o").intent == replacement);
}
TEST_CASE("Restart retains pending orders, exact cash and fill identities; ambiguous remote history blocks",
          "[execution]") {
    Temp temp;
    auto path = temp.dir / "account.json";
    {
        Execution e(funds(), limits(), path);
        ready(e);
        REQUIRE_THROWS(Execution(funds(), limits(), path));
        REQUIRE(e.submit(buy(), 10).accepted);
        e.fill({"f", "o", 10, 1, false});
        REQUIRE(e.cancel("o", 10).accepted);
    }
    Execution restarted(funds(), limits(), path);
    REQUIRE(restarted.health() == Health::Starting);
    REQUIRE_FALSE(restarted.reconcile(remote()));
    REQUIRE(restarted.orders().at("o").cancel_pending);
    restarted.fill({"f", "o", 10, 1, false});
    REQUIRE(restarted.portfolio().cash() == decimal("999.99"));
    auto snap = remote();
    snap.cash = decimal("999.99");
    snap.positions["A"] = {1, 10};
    snap.command_fence = 2;
    snap.orders["o"] = {buy(), State::Partial, 1};
    auto alien = snap;
    alien.orders["other"] = {buy("other"), State::New, 0};
    REQUIRE_FALSE(restarted.reconcile(alien));
    REQUIRE(restarted.reconcile(snap));
    books(restarted);
    REQUIRE(restarted.submit(buy(), 10).reason == "duplicate_order_id");
    REQUIRE(restarted.submit(buy("overlap"), 10).reason == "position_limit");
    restarted.stop();
    REQUIRE_FALSE(restarted.reconcile(snap));
}
TEST_CASE("Corrupt checkpoint and failed durable admission block dispatch", "[execution]") {
    Temp temp;
    auto path = temp.dir / "account.json";
    SECTION("truncated checkpoint") {
        std::ofstream(path) << "{";
        REQUIRE_THROWS(Execution(funds(), limits(), path));
    }
    SECTION("failed persist") {
        Execution e(funds(), limits(), path);
        ready(e);
        Quiet strategy;
        Recording adapter;
        Session session(e, strategy, adapter);
        std::filesystem::create_directory(path.string() + ".tmp");
        REQUIRE_THROWS(session.handle(CreateRequest{buy(), 10}));
        REQUIRE(adapter.sent == 0);
        REQUIRE(e.health() == Health::Degraded);
        REQUIRE_FALSE(e.reconcile(remote()));
    }
}
TEST_CASE("Bounded threaded ingress faults on overflow and drains accepted private executions",
          "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    Quiet strategy;
    struct Block : Recording {
        std::latch entered{1}, release{1};
        void send(const Intent &i, BookView view, Execution &owner) override {
            Recording::send(i, view, owner);
            entered.count_down();
            release.wait();
        }
    } transport;
    Session session(e, strategy, transport);
    session.handle(snapshot("A"));
    session.handle(snapshot("B"));
    Runtime<2> runtime(session);
    REQUIRE(runtime.post(CreateRequest{buy(), 10}));
    transport.entered.wait();
    bool a = runtime.post(Fill{"f", "o", 10, 1, false});
    bool b = runtime.post(CreateRequest{buy("queued", 1), 10});
    bool c = runtime.post(CreateRequest{buy("overflow", 1), 10});
    transport.release.count_down();
    runtime.finish();
    REQUIRE(a);
    REQUIRE(b);
    REQUIRE_FALSE(c);
    REQUIRE(runtime.overflowed());
    REQUIRE(e.counters().faults == 1);
    REQUIRE(e.health() == Health::Stopped);
    REQUIRE(e.portfolio().position("A").lots == 1);
    REQUIRE(transport.sent == 1);
}
TEST_CASE("Mock IOC honors visible liquidity and does not reuse consumed levels", "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    Quiet strategy;
    PaperTransport t;
    Session s(e, strategy, t);
    s.handle(snapshot("A"));
    s.handle(snapshot("B"));
    s.handle(CreateRequest{buy("first", 4), 10});
    auto sell = buy("sell", 2);
    sell.side = Side::Sell;
    sell.price = 9;
    s.handle(CreateRequest{sell, 10});
    s.handle(CreateRequest{buy("second", 3), 10});
    REQUIRE(e.orders().at("second").filled == 1);
    REQUIRE(e.orders().at("second").state == State::Cancelled);
    s.handle(Market{"A", {2, 2, false, {{9, 4}}, {}}, 11});
    s.handle(CreateRequest{buy("exhausted", 1), 11});
    REQUIRE(e.orders().at("exhausted").filled == 0);
    s.handle(Market{"A", {3, 3, false, {}, {{10, 2}}}, 12});
    s.handle(CreateRequest{buy("reset", 1), 12});
    REQUIRE(e.orders().at("reset").state == State::Filled);
}
TEST_CASE("Operator stop suppresses queued creates while draining admitted fills and joining",
          "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    Quiet strategy;
    struct Slow : Recording {
        std::latch entered{1}, release{1};
        void send(const Intent &i, BookView v, Execution &owner) override {
            entered.count_down();
            release.wait();
            Recording::send(i, v, owner);
        }
    } transport;
    Session session(e, strategy, transport);
    session.handle(snapshot("A"));
    session.handle(snapshot("B"));
    Runtime<4> runtime(session);
    REQUIRE(runtime.post(CreateRequest{buy(), 10}));
    transport.entered.wait();
    bool create = runtime.post(CreateRequest{buy("unsent", 1), 10});
    bool fill = runtime.post(Fill{"f", "o", 10, 1, false});
    runtime.request_stop();
    bool late = runtime.post(CreateRequest{buy("late", 1), 10});
    transport.release.count_down();
    runtime.shutdown();
    runtime.shutdown();
    REQUIRE(create);
    REQUIRE(fill);
    REQUIRE_FALSE(late);
    REQUIRE(transport.sent == 1);
    REQUIRE(e.portfolio().position("A").lots == 1);
    REQUIRE(e.reason() == "stopped_with_outstanding_orders");
}
TEST_CASE("Delayed amendment acknowledgement and stale reconciliation cannot release a later reservation",
          "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    REQUIRE(e.submit(buy(), 10).accepted);
    e.update("o", State::New, 0);
    REQUIRE(e.amend("o", 10, 5, 10).accepted);
    e.amend_ack("o", 2, true);
    REQUIRE(e.amend("o", 10, 1, 10).accepted);
    e.amend_ack("o", 2, true);
    REQUIRE(e.orders().at("o").intent.lots == 5);
    REQUIRE(e.submit(buy("overlap", 2), 10).reason == "position_limit");
    auto snap = remote();
    snap.command_fence = 2;
    snap.orders["o"] = {buy("o", 5), State::New, 0};
    REQUIRE_FALSE(e.reconcile(snap));
    REQUIRE(e.orders().at("o").amendment.has_value());
    snap.command_fence = 3;
    snap.orders["o"] = {buy("o", 1), State::New, 0};
    REQUIRE(e.reconcile(snap));
    books(e);
    REQUIRE(e.submit(buy("after-fence", 5), 10).accepted);
}
TEST_CASE("Stop during a strategy callback blocks its resulting intent", "[execution]") {
    Execution e(funds(), limits());
    ready(e);
    struct PausedStrategy : Strategy {
        std::latch entered{1}, release{1};
        std::optional<Intent> on_book(const std::string &, BookView) override {
            entered.count_down();
            release.wait();
            return buy();
        }
    } strategy;
    Recording transport;
    Session session(e, strategy, transport);
    Runtime<2> runtime(session);
    REQUIRE(runtime.post(snapshot("A")));
    strategy.entered.wait();
    runtime.request_stop();
    strategy.release.count_down();
    runtime.shutdown();
    REQUIRE(transport.sent == 0);
    REQUIRE(e.orders().empty());
}
