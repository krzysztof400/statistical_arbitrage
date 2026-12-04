#include "replay_transport.hpp"
#include "build_info.hpp"
#include "replay.hpp"
#include <istream>
#include <utility>

namespace {
constexpr int protocol_version = 1;
}
#include <ostream>

namespace arb {
namespace {
Integer number(const Json::Value &value) {
    if ((value.type() != Json::intValue && value.type() != Json::uintValue) ||
        !value.isInt64() || value.asInt64() < 0)
        throw std::invalid_argument("expected nonnegative replay integer");
    return value.asInt64();
}
std::string string(const Json::Value &value) {
    if (!value.isString() || value.asString().empty())
        throw std::invalid_argument("expected nonempty replay string");
    return value.asString();
}
bool boolean(const Json::Value &value) {
    if (!value.isBool())
        throw std::invalid_argument("expected replay boolean");
    return value.asBool();
}
std::vector<Level> levels(const Json::Value &value) {
    if (!value.isArray())
        throw std::invalid_argument("expected replay book levels");
    std::vector<Level> result;
    for (const auto &row : value) {
        if (!row.isArray() || row.size() != 2)
            throw std::invalid_argument("expected replay [price, lots]");
        result.push_back({number(row[0]), number(row[1])});
    }
    return result;
}
const std::map<std::string, State> states{
    {"New", State::New}, {"PartiallyFilled", State::Partial}, {"Filled", State::Filled},
    {"Cancelled", State::Cancelled}, {"Rejected", State::Rejected}, {"Expired", State::Expired},
};

class ReplayTransport final : public Transport {
    Json::Value commands_{Json::arrayValue};

    void command(const std::string &action, const std::string &id, Execution &owner,
                 const Intent *intent = nullptr) {
        Json::Value row;
        row["action"] = action;
        row["id"] = id;
        row["sequence"] = Json::UInt64(owner.command_sequence());
        if (intent) {
            row["symbol"] = intent->symbol;
            row["side"] = intent->side == Side::Buy ? "Buy" : "Sell";
            row["price"] = Json::Int64(intent->price);
            row["lots"] = Json::Int64(intent->lots);
            row["reduce_only"] = intent->reduce_only;
        }
        commands_.append(std::move(row));
    }

  public:
    void send(const Intent &intent, BookView, Execution &owner) override {
        command("create", intent.id, owner, &intent);
    }
    void amend(const Intent &intent, Execution &owner) override {
        command("amend", intent.id, owner, &intent);
    }
    void cancel(const std::string &id, Execution &owner) override {
        command("cancel", id, owner);
    }
    Json::Value take() { return std::exchange(commands_, Json::Value(Json::arrayValue)); }
};

Input public_event(const Json::Value &row, Integer time, bool fixed_pair) {
    auto kind = string(row["kind"]);
    auto symbol = string(row["symbol"]);
    if (kind == "reset")
        return BookReset{symbol, time};
    if (kind == "book") {
        auto exchange_time = fixed_pair || row.isMember("exchange_time_ns") ? number(row["exchange_time_ns"]) : time;
        if (exchange_time > time)
            throw std::invalid_argument("exchange book time exceeds delivery time");
        return Market{symbol, {number(row["update_id"]), number(row["sequence"]),
                              boolean(row["snapshot"]), levels(row["bids"]), levels(row["asks"])}, time, exchange_time};
    }
    throw std::invalid_argument("unknown public replay event");
}

Input private_event(const Json::Value &row) {
    auto kind = string(row["kind"]);
    auto id = string(row["id"]);
    if (kind == "fill")
        return Fill{string(row["execution_id"]), id, number(row["price"]), number(row["lots"]),
                    boolean(row["maker"])};
    if (kind == "order")
        return OrderReport{id, states.at(string(row["status"])), number(row["filled"])};
    if (kind == "amend_ack")
        return AmendAck{id, static_cast<std::uint64_t>(number(row["sequence"])), boolean(row["accepted"])};
    if (kind == "cancel_reject")
        return CancelReject{id, static_cast<std::uint64_t>(number(row["sequence"]))};
    throw std::invalid_argument("unknown private replay event");
}

Json::Value summary(const Execution &owner, const Strategy &strategy) {
    const auto &p = owner.portfolio();
    Json::Value result;
    result["cash"] = p.cash().get_str();
    auto equity = p.equity();
    result["equity"] = equity ? Json::Value(equity->get_str()) : Json::Value();
    result["fills"] = Json::UInt64(owner.counters().fills);
    result["shutdown"] = owner.reason();
    result["orders"] = Json::Value(Json::objectValue);
    for (const auto &[id, order] : owner.orders()) {
        auto &row = result["orders"][id];
        for (const auto &[name, state] : states)
            if (state == order.state)
                row["status"] = name;
        row["filled"] = Json::Int64(order.filled);
        row["price"] = Json::Int64(order.intent.price);
        row["lots"] = Json::Int64(order.intent.lots);
    }
    for (const auto &[symbol, _] : p.instruments()) {
        const auto &position = p.position(symbol);
        auto &row = result["positions"][symbol];
        row["lots"] = Json::Int64(position.lots);
        row["basis"] = position.basis.get_str();
        row["fees"] = position.fees.get_str();
        row["realized_pnl"] = position.realized.get_str();
    }
    if (const auto status = strategy.pair_status()) {
        auto &row = result["strategy"];
        row["phase"] = status->phase;
        row["evaluation_start_ns"] = status->evaluation_start_ns ? Json::Value(Json::Int64(*status->evaluation_start_ns)) : Json::Value();
        row["unwind_deadline_ns"] = status->unwind_deadline_ns ? Json::Value(Json::Int64(*status->unwind_deadline_ns)) : Json::Value();
        row["incomplete_batches"] = Json::UInt64(status->incomplete_batches);
        row["unwind_attempts"] = Json::UInt64(status->unwind_attempts);
        row["invalid_or_stale_ns"] = Json::Int64(status->invalid_or_stale_ns);
    }
    return result;
}
} // namespace

void run_replay(Execution &owner, Strategy &strategy, std::istream &input, std::ostream &output) {
    ReplayTransport transport;
    Session session(owner, strategy, transport);
    Integer barrier = 0, time = 0;
    std::optional<Integer> cutoff;
    const bool fixed_pair = strategy.pair_status().has_value();
    std::map<std::string, Integer> fences{{"public", 0}, {"private", 0}, {"control", 0}};
    for (std::string line; std::getline(input, line);) {
        const auto request = parse_json(line);
        auto channel = string(request["channel"]);
        auto next_barrier = number(request["barrier"]);
        auto next_time = number(request["time_ns"]);
        auto sequence = number(request["sequence"]);
        auto &fence = fences.at(channel);
        if (number(request["version"]) != protocol_version || next_time < time || next_barrier <= 0 ||
            next_barrier - 1 != barrier || sequence <= 0 || sequence - 1 != fence)
            throw std::invalid_argument("invalid replay barrier or channel fence");
        const auto &event = request["event"];
        if (next_barrier == 1 && (channel != "control" || event["kind"] != "start" || next_time != 0))
            throw std::invalid_argument("replay must start at virtual time zero");
        barrier = next_barrier;
        time = next_time;
        fence = sequence;
        auto rejected = owner.counters().rejected;
        bool stop = false;
        bool trading = !cutoff || time <= *cutoff;
        Json::Value response;
        if (channel == "public")
            session.handle(public_event(event, time, fixed_pair), {}, time, trading);
        else if (channel == "private")
            session.handle(private_event(event), {}, time, trading);
        else {
            auto kind = string(event["kind"]);
            if (kind == "timer")
                session.handle(Timer{time}, {}, time, trading);
            else if (kind == "stop") {
                session.finish_strategy(time);
                session.stop();
                response["result"] = summary(owner, strategy);
                stop = true;
            } else if (kind == "start" && barrier == 1) {
                if (fixed_pair)
                    cutoff = number(event["market_cutoff_ns"]);
                response["build"] = build_info();
            } else
                throw std::invalid_argument("unknown replay control event");
        }
        if (owner.counters().faults)
            throw std::runtime_error(owner.last_fault());
        response["version"] = protocol_version;
        response["barrier"] = Json::Int64(barrier);
        response["channel"] = channel;
        response["sequence"] = Json::Int64(fence);
        response["command_fence"] = Json::UInt64(owner.command_sequence());
        response["commands"] = transport.take();
        if (owner.counters().rejected != rejected)
            response["reject"] = session.last_reject();
        if (fixed_pair && owner.counters().rejected != rejected) {
            auto &rows = response["rejections"];
            rows = Json::arrayValue;
            for (const auto &[id, reason] : session.create_rejections()) {
                Json::Value row;
                row["id"] = id;
                row["reason"] = reason;
                rows.append(std::move(row));
            }
        }
        output << compact(response) << std::endl;
        if (!output)
            throw std::runtime_error("replay response could not be written");
        if (stop)
            return;
    }
    throw std::runtime_error("replay input closed before stop");
}
} // namespace arb
