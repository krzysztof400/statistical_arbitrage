#include "build_info.hpp"
#include "paper.hpp"
#include "replay.hpp"
#include "replay_transport.hpp"
#include <iostream>

using namespace arb;
namespace {
Integer integer(const Json::Value &v) {
    if ((v.type() != Json::intValue && v.type() != Json::uintValue) || !v.isInt64() || v.asInt64() < 0)
        throw std::invalid_argument("expected nonnegative integer in paper config");
    return v.asInt64();
}
Money money(const Json::Value &v) {
    if (!v.isString())
        throw std::invalid_argument("expected decimal string");
    return decimal(v.asString());
}
Level level(const Json::Value &v) {
    if (!v.isArray() || v.size() != 2)
        throw std::invalid_argument("expected [price,lots]");
    return {integer(v[0]), integer(v[1])};
}
std::unique_ptr<Strategy> make_strategy(const Json::Value &c, bool replay) {
    const auto &o = c["fixture_order"];
    if (o["side"] != "Buy" && o["side"] != "Sell")
        throw std::invalid_argument("invalid side");
    Intent order{o["id"].asString(), o["symbol"].asString(), o["side"] == "Buy" ? Side::Buy : Side::Sell,
                 integer(o["price"]), integer(o["lots"]), replay && o.get("reduce_only", false).asBool()};
    auto order_type = o.get("order_type", "IOC").asString();
    if (replay && order_type != "IOC" && order_type != "Limit" && order_type != "PostOnly")
        throw std::invalid_argument("unsupported replay fixture order type");
    return std::make_unique<FixtureStrategy>(order, replay && o.isMember("timer_ns"), !replay || order_type == "IOC");
}
} // namespace
int main(int argc, char **argv) try {
    std::filesystem::path config = DEFAULT_PAPER_CONFIG, checkpoint;
    bool threaded = false, replay = false;
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--build-info") {
            std::cout << compact(build_info()) << '\n';
            return 0;
        }
        if (arg == "--config" && i + 1 < argc)
            config = argv[++i];
        else if (arg == "--checkpoint" && i + 1 < argc)
            checkpoint = argv[++i];
        else if (arg == "--replay")
            replay = true;
        else if (arg == "--threaded")
            threaded = true;
        else
            throw std::invalid_argument(
                "usage: bot [--build-info] [--config FILE] [--checkpoint FILE] [--threaded] [--replay]");
    }
    if (replay && (threaded || !checkpoint.empty()))
        throw std::invalid_argument("replay requires a fresh synchronous session");
    auto c = load_json(config);
    if (c["mode"] != (replay ? "replay" : "paper"))
        throw std::invalid_argument("unsupported engine mode");
    auto instruments = read_instruments(c);
    if (instruments.size() != 2)
        throw std::invalid_argument("engine requires two symbols");
    auto &r = c["risk"];
    Limits limits{integer(r["max_order"]),        integer(r["max_position"]),
                  integer(r["max_age_ns"]),       integer(r["requests_per_second"]),
                  money(r["max_order_notional"]), money(r["max_gross"]),
                  money(r["max_loss"]),           money(r["leverage"])};
    Portfolio portfolio(instruments, money(c["initial_cash"]), money(c["maker_bps"]),
                        money(c["taker_bps"]));
    AccountSnapshot remote{portfolio.cash(), {}, {}};
    for (auto &[s, m] : instruments)
        remote.positions[s] = {};
    auto strategy = make_strategy(c, replay);
    Execution execution(std::move(portfolio), limits, checkpoint);
    if (!execution.reconcile(remote))
        throw std::runtime_error(execution.reason());
    if (replay) {
        run_replay(execution, *strategy, std::cin, std::cout);
        return 0;
    }
    PaperTransport transport;
    Session session(execution, *strategy, transport);
    std::unique_ptr<Runtime<>> runtime;
    int worker_cpu = -1;
    if (c.isMember("worker_cpu")) {
        if (!c["worker_cpu"].isInt() || c["worker_cpu"].asInt() < 0)
            throw std::invalid_argument("invalid worker_cpu");
        worker_cpu = c["worker_cpu"].asInt();
    }
    if (threaded)
        runtime = std::make_unique<Runtime<>>(session, worker_cpu);
    for (const auto &row : c["snapshots"]) {
        Input event = Market{row["symbol"].asString(),
                             {1, 1, true, {level(row["bid"])}, {level(row["ask"])}},
                             integer(row["time_ns"])};
        if (!runtime)
            session.handle(std::move(event));
        else if (!runtime->post(std::move(event)))
            throw std::runtime_error("ingress_overflow");
    }
    if (runtime)
        runtime->finish();
    else
        session.stop();
    auto &p = execution.portfolio();
    Json::Value result;
    result["suppressed_commands"] = Json::UInt64(session.suppressed_commands());
    result["orders"] = Json::UInt64(execution.orders().size());
    result["fills"] = Json::UInt64(execution.counters().fills);
    result["last_fault"] = execution.last_fault();
    result["shutdown"] = execution.reason();
    result["faults"] = Json::UInt64(execution.counters().faults);
    result["cash"] = display(p.cash());
    if (auto equity = p.equity())
        result["equity"] = display(*equity);
    else
        result["equity"] = Json::nullValue;
    result["rejection"] = session.last_reject();
    std::cout << compact(result) << '\n';
    return execution.counters().fills && !execution.counters().faults ? 0 : 1;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
