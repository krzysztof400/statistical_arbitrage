#include "private_stream.hpp"
#include "signing.hpp"
#include <array>
#include <charconv>
#include <limits>

namespace arb::bybit {
namespace {
using namespace std::chrono_literals;
constexpr auto auth_id = "private-auth";
constexpr auto subscribe_id = "private-subscription";
constexpr auto ping_id = "private-heartbeat";
constexpr std::array topics{"order.linear", "execution.linear", "position.linear", "wallet"};

void check_ack(const Json::Value &message, const char *rejection) {
    if (!message["success"].isBool())
        throw std::runtime_error("invalid Bybit private WebSocket acknowledgment");
    if (!message["success"].asBool())
        throw std::invalid_argument(rejection);
}

void count_rows(const Json::Value &message, PrivateStreamResult &result) {
    if (!message["topic"].isString())
        return;
    const auto topic = result.rows_by_topic.find(message["topic"].asString());
    if (topic == result.rows_by_topic.end())
        return;
    const auto &time = message["creationTime"];
    const auto &rows = message["data"];
    if (!message["id"].isString() || message["id"].asString().empty() ||
        (time.type() != Json::intValue && time.type() != Json::uintValue) ||
        !time.isInt64() || time.asInt64() <= 0 || !rows.isArray())
        throw std::runtime_error("invalid Bybit private WebSocket event envelope");

    for (const auto &row : rows) {
        if (!row.isObject())
            throw std::runtime_error("invalid Bybit private WebSocket event row");
        if (topic->first == "wallet") {
            if (row["accountType"] != "UNIFIED" || !row["coin"].isArray())
                throw std::runtime_error("invalid Bybit private WebSocket wallet event");
        } else if (row["category"] != "linear" || !row["symbol"].isString() || row["symbol"].asString().empty()) {
            throw std::runtime_error("invalid Bybit private WebSocket linear event");
        }
    }
    topic->second += rows.size();
}

void check_pong(const Json::Value &message) {
    const auto &args = message["args"];
    if (!args.isArray() || args.size() != 1 || !args[0].isString())
        throw std::runtime_error("invalid Bybit private WebSocket heartbeat");
    const auto text = args[0].asString();
    Integer time{};
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), time);
    if (error != std::errc{} || end != text.data() + text.size() || time <= 0)
        throw std::runtime_error("invalid Bybit private WebSocket heartbeat");
}

PrivateStreamResult run_session(StreamSocket &socket, const std::string &key, const std::string &secret,
                                Integer now_ms, unsigned attempt) {
    constexpr Integer validity_ms = 5000;
    if (now_ms <= 0 || now_ms > std::numeric_limits<Integer>::max() - validity_ms)
        throw std::invalid_argument("invalid Bybit UTC time");
    const auto expires = now_ms + validity_ms;
    Json::Value auth;
    auth["op"] = "auth";
    auth["req_id"] = auth_id;
    auth["args"].append(key);
    auth["args"].append(Json::Int64(expires));
    auth["args"].append(hmac_sha256_hex("GET/realtime" + std::to_string(expires), secret));
    socket.send(compact(auth));

    const auto started = StreamSocket::Clock::now();
    const auto ping_at = started + 20s;
    auto deadline = started + 5s;
    enum class Phase { Auth, Subscribe, BeforePing, Pong };
    auto phase = Phase::Auth;
    PrivateStreamResult result{{}, attempt};
    Json::Value subscribe;
    subscribe["op"] = "subscribe";
    subscribe["req_id"] = subscribe_id;
    for (const auto *topic : topics) {
        subscribe["args"].append(topic);
        result.rows_by_topic.emplace(topic, 0);
    }

    for (;;) {
        const auto text = socket.receive_until(deadline);
        if (!text) {
            if (phase == Phase::Auth)
                throw std::runtime_error("Bybit private WebSocket authentication timed out");
            if (phase == Phase::Subscribe)
                throw std::runtime_error("Bybit private WebSocket subscription timed out");
            if (phase == Phase::Pong)
                throw std::runtime_error("Bybit private WebSocket heartbeat timed out");
            Json::Value ping;
            ping["op"] = "ping";
            ping["req_id"] = ping_id;
            socket.send(compact(ping));
            phase = Phase::Pong;
            deadline = StreamSocket::Clock::now() + 5s;
            continue;
        }

        const auto message = parse_stream_message(*text);
        if (phase == Phase::Auth) {
            if (message["op"] == "auth" && matches_stream_request(message, auth_id)) {
                check_ack(message, "Bybit private WebSocket authentication rejected");
                socket.send(compact(subscribe));
                phase = Phase::Subscribe;
                deadline = StreamSocket::Clock::now() + 10s;
            }
        } else if (phase == Phase::Subscribe && message["op"] == "subscribe" &&
                   matches_stream_request(message, subscribe_id)) {
            check_ack(message, "Bybit private WebSocket subscription rejected");
            phase = Phase::BeforePing;
            deadline = ping_at;
        } else if (phase == Phase::Pong && message["op"] == "pong" && matches_stream_request(message, ping_id)) {
            check_pong(message);
            return result;
        } else {
            count_rows(message, result);
        }
    }
}
} // namespace

PrivateStreamResult probe_private_stream(const std::string &key, const std::string &secret,
                                         const StreamConnector &connect, const std::function<Integer()> &utc_ms) {
    validate_credentials(key, secret);
    constexpr unsigned max_attempts = 3;
    for (unsigned attempt = 1; ; ++attempt) {
        try {
            auto socket = connect(attempt);
            return run_session(*socket, key, secret, utc_ms(), attempt);
        } catch (const std::runtime_error &) {
            if (attempt == max_attempts)
                throw;
        }
    }
}

PrivateStreamResult probe_testnet_private_stream(const std::string &key, const std::string &secret) {
    return probe_private_stream(key, secret, testnet_connector(TestnetStream::Private), [] {
        return std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count();
    });
}
} // namespace arb::bybit
