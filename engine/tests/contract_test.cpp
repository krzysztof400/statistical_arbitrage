#include "replay.hpp"
#include "paper.hpp"
#include <catch2/catch_test_macros.hpp>
using namespace arb;
namespace {
Json::Value fixture(const char *name) { return load_json(std::filesystem::path(FIXTURE_DIR) / name); }
Money exact(const Json::Value &v) {
    auto text = v.asString();
    if (text.find('/') == std::string::npos)
        return decimal(text);
    Money value(text, 10);
    value.canonicalize();
    return value;
}
void compare(std::optional<Money> actual, const Json::Value &expected) {
    if (expected.isNull())
        REQUIRE_FALSE(actual.has_value());
    else {
        REQUIRE(actual.has_value());
        REQUIRE(*actual == exact(expected));
    }
}
} // namespace
TEST_CASE("Raw v1 records produce all golden normalized fields and executable books", "[contracts]") {
    auto metadata = read_instruments(fixture("instruments.json"));
    auto golden = fixture("replay.json");
    auto replay = normalize(golden, metadata);
    REQUIRE(replay.events == golden["expected_events"]);
    REQUIRE(replay.duplicates == golden["expected_duplicate_count"].asUInt64());
    std::map<std::string, Book> books;
    for (unsigned index = 0; index < replay.events.size(); ++index) {
        auto &e = replay.events[index];
        if (e["kind"] == "book")
            books[e["payload"]["symbol"].asString()].apply(book_update(e["payload"]),
                                                           units(e["time_ns"].asString(), 1, 0));
        if (e["kind"] == "connected" || e["kind"] == "disconnected")
            books.clear();
        for (auto &c : golden["expected_book_checks"]) {
            if (c["after_event"].asUInt() != index)
                continue;
            auto v = books[c["symbol"].asString()].view();
            REQUIRE(v.valid == c["valid"].asBool());
            REQUIRE((v.valid ? Json::Value(std::to_string(v.bid.price)) : Json::Value()) == c["best_bid"]);
            REQUIRE((v.valid ? Json::Value(std::to_string(v.ask.price)) : Json::Value()) == c["best_ask"]);
        }
    }
    auto bad = fixture("rejections.json");
    for (const auto &c : bad["cases"]) {
        CAPTURE(c["name"].asString());
        Json::Value m;
        m["schema_version"] = 1;
        m["sessions"].append("s0");
        m["records"] = c["records"];
        try {
            normalize(m, metadata);
            FAIL("expected rejection");
        } catch (const ReplayError &error) {
            REQUIRE(error.what() == c["expected_error"].asString());
            REQUIRE(error.source == c["expected_source"]);
        }
    }
}
TEST_CASE("Portfolio matches every v1 accounting checkpoint, total and display case", "[contracts]") {
    auto meta = read_instruments(fixture("instruments.json"));
    auto v = fixture("accounting.json");
    Portfolio p(meta, exact(v["initial_cash"]), exact(v["maker_bps"]), exact(v["taker_bps"]));
    unsigned n = 0;
    for (unsigned i = 0; i < v["actions"].size(); ++i) {
        auto &a = v["actions"][i];
        auto s = a["symbol"].asString();
        if (a["kind"] == "fill") {
            auto value =
                p.fill(s, a["side"] == "Buy" ? Side::Buy : Side::Sell, units(a["price"].asString(), 1, 1),
                       units(a["quantity"].asString(), 1, 1), a["liquidity"] == "maker");
            compare(value, v["expected_fill_notionals"][n++]);
        } else if (a["kind"] == "mark")
            p.mark(s, exact(a["price"]));
        else
            p.funding(s, exact(a["mark"]), exact(a["rate"]));
        for (auto &c : v["expected_checkpoints"])
            if (c["after_action"].asUInt() == i) {
                auto &pos = p.position(s);
                compare(Money(pos.lots), c["position"]);
                compare(pos.basis, c["basis"]);
                compare(pos.realized, c["realized"]);
                compare(p.average(s), c["average_entry_ticks"]);
                compare(p.equity(), c["equity"]);
            }
    }
    Money realized = 0, unrealized = 0, fees = 0, funding = 0;
    for (auto &row : v["expected_positions"]) {
        auto s = row["symbol"].asString();
        auto &pos = p.position(s);
        compare(Money(pos.lots), row["position"]);
        compare(p.average(s), row["average_entry_ticks"]);
        compare(pos.basis, row["basis"]);
        compare(pos.mark, row["mark"]);
        compare(pos.realized, row["realized"]);
        compare(p.unrealized(s), row["unrealized"]);
        compare(pos.fees, row["fees"]);
        compare(pos.funding, row["funding"]);
        unrealized += *p.unrealized(s);
        realized += pos.realized;
        fees += pos.fees;
        funding += pos.funding;
    }
    auto &t = v["expected_totals"];
    compare(realized, t["realized"]);
    compare(unrealized, t["unrealized"]);
    compare(funding, t["funding"]);
    compare(fees, t["fees"]);
    compare(p.cash(), t["cash"]);
    compare(p.equity(), t["equity"]);
    REQUIRE(display(*p.equity()) == v["expected_equity_display"].asString());
    for (auto &c : v["fee_cases"]) {
        auto s = c["symbol"].asString();
        Money before = p.position(s).fees;
        p.fill(s, Side::Buy, units(c["price"].asString(), 1, 1), units(c["quantity"].asString(), 1, 1),
               c["liquidity"] == "maker");
        compare(Money(p.position(s).fees - before), c["expected_fee"]);
    }
    for (auto &c : v["rounding_cases"])
        REQUIRE(display(exact(c["exact"])) == c["display"].asString());
}
TEST_CASE("Out-of-order snapshots cannot revive executable liquidity", "[contracts]") {
    Book b;
    BookUpdate snap{1, 1, true, {{10, 1}}, {{11, 1}}};
    REQUIRE(b.apply(snap, 30).valid);
    REQUIRE_FALSE(b.apply(snap, 28).valid);
    REQUIRE_FALSE(b.apply(snap, 29).valid);
    REQUIRE_FALSE(b.apply({2, 2, false, {{9, 1}}, {}}, 30).valid);
    REQUIRE(b.apply(snap, 31).valid);
}
TEST_CASE("Paper strategy orders reproduce the shared fill sequence and basis checkpoints", "[contracts]") {
    auto meta = read_instruments(fixture("instruments.json"));
    auto v = fixture("accounting.json");
    Portfolio p(meta, exact(v["initial_cash"]), exact(v["maker_bps"]), exact(v["taker_bps"]));
    Execution engine(std::move(p), {10, 20, 100, 100, 10, 50, 50, 1});
    AccountSnapshot blank{exact(v["initial_cash"]), {}, {}};
    for (auto &[symbol, m] : meta)
        blank.positions[symbol] = {};
    REQUIRE(engine.reconcile(blank));
    struct NextFill : Strategy {
        std::optional<Intent> next;
        std::optional<Intent> on_book(const std::string &, BookView) override {
            return std::exchange(next, {});
        }
    } strategy;
    PaperTransport transport;
    Session session(engine, strategy, transport);
    for (auto &[symbol, m] : meta)
        session.handle(Market{symbol, {1, 1, true, {{40, 1}}, {{41, 1}}}, 0});
    for (unsigned i = 0; i < v["actions"].size(); ++i) {
        auto &a = v["actions"][i];
        if (a["kind"] != "fill")
            continue;
        auto symbol = a["symbol"].asString();
        auto price = units(a["price"].asString(), 1, 1), lots = units(a["quantity"].asString(), 1, 1);
        bool buy = a["side"] == "Buy";
        auto id = "fixture-" + std::to_string(i);
        strategy.next = Intent{id, symbol, buy ? Side::Buy : Side::Sell, price, lots};
        session.handle(Market{
            symbol, {1, 1, true, {{price - (buy ? 1 : 0), lots}}, {{price + (buy ? 0 : 1), lots}}}, i + 1});
        REQUIRE(engine.orders().at(id).state == State::Filled);
        auto &pos = engine.portfolio().position(symbol);
        for (const auto &c : v["expected_checkpoints"])
            if (c["after_action"].asUInt() == i) {
                compare(Money(pos.lots), c["position"]);
                compare(pos.basis, c["basis"]);
                compare(pos.realized, c["realized"]);
            }
    }
    REQUIRE(engine.counters().fills == v["expected_fill_notionals"].size());
    for (auto &row : v["expected_positions"]) {
        auto &pos = engine.portfolio().position(row["symbol"].asString());
        compare(pos.fees, row["fees"]);
        compare(pos.basis, row["basis"]);
        compare(pos.realized, row["realized"]);
    }
}
