#include "replay.hpp"
#include <algorithm>
#include <fstream>
#include <set>
#include <sstream>
#include <tuple>

namespace arb {
namespace {
Json::Value read(std::istream &in) {
    Json::CharReaderBuilder builder;
    builder["rejectDupKeys"] = true;
    builder["failIfExtra"] = true;
    builder["allowComments"] = false;
    builder["allowTrailingCommas"] = false;
    Json::Value result;
    std::string errors;
    if (!Json::parseFromStream(builder, in, &result, &errors))
        throw std::invalid_argument(errors);
    return result;
}
std::string str(const Json::Value &v) {
    if (!v.isString())
        throw std::invalid_argument("expected string");
    return v.asString();
}
Integer number(const Json::Value &v, const char *error = "integer_range") {
    if ((v.type() != Json::intValue && v.type() != Json::uintValue) || !v.isInt64() || v.asInt64() < 0)
        throw std::invalid_argument(error);
    return v.asInt64();
}
Integer time_field(const Json::Value &obj, const char *field) {
    if (!obj.isMember(field))
        throw std::invalid_argument("missing_timestamp");
    return timestamp_ns(number(obj[field], "invalid_timestamp"));
}
void version(const Json::Value &v) {
    if (number(v["schema_version"]) != 1)
        throw std::invalid_argument("unsupported schema_version");
}
Json::Value levels(const Json::Value &array, const Instrument &m, bool bid) {
    if (!array.isArray())
        throw std::invalid_argument("expected levels");
    std::map<Integer, Integer> values;
    for (const auto &level : array) {
        if (!level.isArray() || level.size() != 2)
            throw std::invalid_argument("invalid level");
        if (!values.emplace(units(str(level[0]), m.tick, 1), units(str(level[1]), m.lot, 0)).second)
            throw std::invalid_argument("duplicate price");
    }
    Json::Value out(Json::arrayValue);
    auto append = [&](const auto &level) {
        Json::Value row;
        row.append(std::to_string(level.first));
        row.append(std::to_string(level.second));
        out.append(row);
    };
    if (bid)
        std::for_each(values.rbegin(), values.rend(), append);
    else
        std::for_each(values.begin(), values.end(), append);
    return out;
}
struct Event {
    int priority;
    Integer time;
    Json::Value json;
    auto key() const { return std::tuple(time, json["session_order"].asUInt(), priority, json["source"]); }
};
struct Session {
    std::optional<Integer> begin, end;
    std::map<std::string, int> epochs;
    std::map<std::string, Integer> last_time;
    std::map<Json::Value, Json::Value> seen;
    Json::Value first_source;
    bool closed{};
};
Json::Value key(std::initializer_list<Json::Value> parts) {
    Json::Value out(Json::arrayValue);
    for (auto &p : parts)
        out.append(p);
    return out;
}
bool duplicate(Session &session, const Json::Value &id, const Json::Value &data) {
    auto [it, inserted] = session.seen.emplace(id, data);
    if (!inserted && it->second != data)
        throw std::invalid_argument("conflicting_duplicate");
    return !inserted;
}
} // namespace
Json::Value load_json(const std::filesystem::path &path) {
    std::ifstream in(path);
    if (!in)
        throw std::runtime_error("unable to open " + path.string());
    return read(in);
}
Json::Value parse_json(const std::string &text) {
    std::istringstream in(text);
    return read(in);
}
std::string compact(const Json::Value &v) {
    Json::StreamWriterBuilder builder;
    builder["indentation"] = "";
    return Json::writeString(builder, v);
}
Instruments read_instruments(const Json::Value &v) {
    version(v);
    Instruments out;
    if (v["venue"] != "bybit" || v["category"] != "linear" || !v["instruments"].isArray())
        throw std::invalid_argument("unsupported metadata");
    for (auto &item : v["instruments"]) {
        Instrument m{decimal(str(item["tick_size"])), decimal(str(item["qty_step"]))};
        if (item.isMember("min_qty"))
            m.min_quantity = decimal(str(item["min_qty"]));
        if (item.isMember("max_qty"))
            m.max_quantity = decimal(str(item["max_qty"]));
        if (item.isMember("min_notional"))
            m.min_notional = decimal(str(item["min_notional"]));
        if (item["quote_coin"] != "USDT" || item["settle_coin"] != "USDT" || m.tick <= 0 || m.lot <= 0 ||
            !out.emplace(str(item["symbol"]), m).second)
            throw std::invalid_argument("invalid metadata");
    }
    return out;
}
Replay normalize(const Json::Value &manifest, const Instruments &instruments) {
    version(manifest);
    const auto &names = manifest["sessions"];
    if (!names.isArray() || names.empty() || !manifest["records"].isArray())
        throw std::invalid_argument("missing manifest");
    std::set<std::string> unique;
    for (const auto &name : names)
        if (str(name).empty() || !unique.insert(str(name)).second)
            throw std::invalid_argument("invalid session");
    std::vector<Session> sessions(names.size());
    std::vector<Event> events;
    std::map<Json::Value, Json::Value> sources;
    Replay result;
    std::vector<Json::Value> records(manifest["records"].begin(), manifest["records"].end());
    std::stable_sort(records.begin(), records.end(),
                     [](const auto &a, const auto &b) { return a["source"] < b["source"]; });
    Integer previous_order = 0;
    for (const auto &r : records) {
        const auto &source = r["source"];
        try {
            if (!source.isArray() || source.size() != 2 || number(source[1]) == 0)
                throw std::invalid_argument("invalid source");
            number(source[0]);
            auto order = number(r["session_order"]);
            const auto &raw = r["message"];
            auto identity = key({raw, r["recv_ns"], r["session_order"]});
            auto [it, inserted] = sources.emplace(source, identity);
            if (!inserted && it->second != identity)
                throw std::invalid_argument("conflicting_duplicate");
            if (order >= names.size() || order < previous_order)
                throw std::invalid_argument("invalid session mapping");
            previous_order = order;
            auto &session = sessions.at(order);
            if (inserted && session.closed)
                throw std::invalid_argument("closed_session");
            units(str(r["recv_ns"]), 1, 0);
            auto emit = [&](int priority, Integer time, const char *kind, const char *clock,
                            Json::Value payload, unsigned item = 0) {
                Json::Value e;
                e["source"] = source;
                e["source"].append(Json::Int64(item));
                e["session_order"] = r["session_order"];
                e["session_id"] = names[static_cast<unsigned>(order)];
                e["recv_ns"] = r["recv_ns"];
                e["kind"] = kind;
                e["time_source"] = clock;
                e["payload"] = std::move(payload);
                events.push_back({priority, time, std::move(e)});
                if (session.first_source.isNull())
                    session.first_source = source;
                if (priority == 1 || priority == 2) {
                    session.begin = std::min(session.begin.value_or(time), time);
                    session.end = std::max(session.end.value_or(time), time);
                }
            };
            if (!raw.isObject())
                throw std::invalid_argument("malformed_message");
            auto marker = raw.get("_meta", "").asString();
            if (marker == "connected" || marker == "disconnected") {
                if (duplicate(session, key({"marker", marker}), {})) {
                    ++result.duplicates;
                    continue;
                }
                session.closed = marker == "disconnected";
                emit(session.closed ? 3 : 0, 0, marker.c_str(), "session_anchor", {});
                continue;
            }
            auto topic = raw.get("topic", "").asString();
            bool book = topic.starts_with("orderbook.");
            if (!book && !topic.starts_with("publicTrade."))
                continue;
            if (std::count(topic.begin(), topic.end(), '.') != (book ? 2 : 1))
                throw std::invalid_argument("invalid topic");
            auto symbol = topic.substr(topic.rfind('.') + 1);
            auto instrument = [&](const Json::Value &data) -> const Instrument & {
                if (data["s"] != symbol)
                    throw std::invalid_argument("symbol_mismatch");
                return instruments.at(symbol);
            };
            const auto &data = raw["data"];
            if (book) {
                auto &m = instrument(data);
                auto time = time_field(raw, "cts");
                auto uid = number(data["u"]), seq = number(data["seq"]);
                if (raw["type"] != "snapshot" && raw["type"] != "delta")
                    throw std::invalid_argument("invalid book type");
                bool snapshot = raw["type"] == "snapshot" || uid == 1;
                Json::Value p;
                p["symbol"] = symbol;
                p["topic"] = topic;
                p["is_snapshot"] = snapshot;
                p["update_id"] = std::to_string(uid);
                p["sequence"] = std::to_string(seq);
                p["bids"] = levels(data["b"], m, true);
                p["asks"] = levels(data["a"], m, false);
                auto &epoch = session.epochs[topic];
                if (snapshot) {
                    if (duplicate(
                            session,
                            key({"snapshot", topic, std::to_string(time), p["update_id"], p["sequence"]}),
                            p)) {
                        ++result.duplicates;
                        continue;
                    }
                    ++epoch;
                }
                p["reset_epoch"] = epoch;
                if (duplicate(session, key({"book", topic, epoch, p["update_id"], p["sequence"], snapshot}),
                              key({p, std::to_string(time)}))) {
                    ++result.duplicates;
                    continue;
                }
                if (time < session.last_time[symbol])
                    throw std::invalid_argument("book_time_regression");
                session.last_time[symbol] = time;
                emit(2, time, "book", "cts", p);
            } else {
                if (!data.isArray())
                    throw std::invalid_argument("invalid trades");
                for (unsigned i = 0; i < data.size(); ++i) {
                    const auto &trade = data[i];
                    auto &m = instrument(trade);
                    auto time = time_field(trade, "T");
                    if (str(trade["i"]).empty() || (trade["S"] != "Buy" && trade["S"] != "Sell"))
                        throw std::invalid_argument("invalid trade");
                    Json::Value p;
                    p["symbol"] = symbol;
                    p["trade_id"] = trade["i"];
                    p["trade_time_ns"] = std::to_string(time);
                    p["side"] = trade["S"];
                    p["price"] = std::to_string(units(str(trade["p"]), m.tick, 1));
                    p["quantity"] = std::to_string(units(str(trade["v"]), m.lot, 1));
                    if (duplicate(session, key({"trade", symbol, trade["i"]}), p)) {
                        ++result.duplicates;
                        continue;
                    }
                    emit(1, time, "trade", "T", p, i);
                }
            }
        } catch (const std::exception &error) {
            throw ReplayError(error.what(), source);
        }
    }
    Integer previous_end = 0;
    for (const auto &session : sessions) {
        if (session.first_source.isNull())
            continue;
        if (!session.begin)
            throw ReplayError("unanchored_session", session.first_source);
        if (*session.begin < previous_end)
            throw ReplayError("session_time_overlap", session.first_source);
        previous_end = *session.end;
    }
    for (auto &e : events) {
        const auto &session = sessions.at(e.json["session_order"].asUInt());
        if (e.priority == 0)
            e.time = *session.begin;
        if (e.priority == 3)
            e.time = *session.end;
        e.json["time_ns"] = std::to_string(e.time);
    }
    std::sort(events.begin(), events.end(),
              [](const Event &a, const Event &b) { return a.key() < b.key(); });
    for (auto &e : events)
        result.events.append(std::move(e.json));
    return result;
}
BookUpdate book_update(const Json::Value &p) {
    if (!p["is_snapshot"].isBool())
        throw std::invalid_argument("invalid snapshot flag");
    BookUpdate out{units(str(p["update_id"]), 1, 0),
                   units(str(p["sequence"]), 1, 0),
                   p["is_snapshot"].asBool(),
                   {},
                   {}};
    auto side = [](const Json::Value &rows, auto &dst) {
        if (!rows.isArray())
            throw std::invalid_argument("expected levels");
        for (auto &row : rows) {
            if (!row.isArray() || row.size() != 2)
                throw std::invalid_argument("invalid level");
            dst.push_back({units(str(row[0]), 1, 1), units(str(row[1]), 1, 0)});
        }
    };
    side(p["bids"], out.bids);
    side(p["asks"], out.asks);
    return out;
}
} // namespace arb
