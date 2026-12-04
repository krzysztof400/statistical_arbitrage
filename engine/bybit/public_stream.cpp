#include "public_stream.hpp"
#include "book_wire.hpp"
#include "rest.hpp"

namespace arb::bybit {
namespace {
using namespace std::chrono_literals;
constexpr auto subscribe_id = "book-subscription";
constexpr auto heartbeat_id = "book-heartbeat";

bool matches_request(const Json::Value &message, const char *id) {
    // Linear acknowledgments can omit req_id or return an empty string.
    return !message.isMember("req_id") || message["req_id"] == "" || message["req_id"] == id;
}

PublicBookResult run_session(PublicSocket &socket, const std::string &symbol,
                             const Instrument &instrument, unsigned attempt) {
    const auto topic = "orderbook.50." + symbol;
    Json::Value subscribe;
    subscribe["op"] = "subscribe";
    subscribe["req_id"] = subscribe_id;
    subscribe["args"].append(topic);
    socket.send(compact(subscribe));

    const auto started = PublicSocket::Clock::now();
    const auto ping_at = started + 20s;
    auto deadline = started + 10s;
    bool subscribed = false;
    bool ping_sent = false;
    Book book;
    PublicBookResult result{{}, 0, 0, attempt};
    for (;;) {
        const auto text = socket.receive_until(deadline);
        if (!text) {
            if (!subscribed || !result.view.valid)
                throw std::runtime_error("Bybit WebSocket subscription or snapshot timed out");
            if (ping_sent)
                throw std::runtime_error("Bybit WebSocket heartbeat timed out");
            Json::Value ping;
            ping["op"] = "ping";
            ping["req_id"] = heartbeat_id;
            socket.send(compact(ping));
            ping_sent = true;
            deadline = PublicSocket::Clock::now() + 5s;
            continue;
        }

        Json::Value message;
        try {
            message = parse_json(*text);
        } catch (const std::invalid_argument &) {
            throw std::runtime_error("invalid Bybit WebSocket JSON");
        }
        if (!message.isObject())
            throw std::runtime_error("invalid Bybit WebSocket message");

        if (message["op"] == "subscribe") {
            if (matches_request(message, subscribe_id)) {
                if (message["success"] != true)
                    throw std::runtime_error("Bybit WebSocket subscription rejected");
                subscribed = true;
            }
        } else if (message["op"] == "ping") {
            if (ping_sent && matches_request(message, heartbeat_id)) {
                if (message["success"] != true || message["ret_msg"] != "pong")
                    throw std::runtime_error("Bybit WebSocket heartbeat rejected");
                return result;
            }
        } else if (message["topic"] == topic) {
            const auto &type = message["type"];
            if (type != "snapshot" && type != "delta")
                throw std::runtime_error("invalid Bybit WebSocket order book message type");
            const auto update = wire::book_update(message["data"], symbol, instrument, type == "snapshot");
            const auto time = wire::book_time_ns(message);
            if (update.snapshot || result.view.valid) {
                result.view = book.apply(update, time);
                if (!result.view.valid)
                    throw std::runtime_error("invalid Bybit WebSocket order book");
                result.update_id = update.id;
                result.sequence = update.sequence;
            }
        }
        if (subscribed && result.view.valid && !ping_sent)
            deadline = ping_at;
    }
}
} // namespace

PublicBookResult probe_public_book(
    const std::string &symbol, const Instrument &instrument,
    const std::function<std::unique_ptr<PublicSocket>(unsigned attempt)> &connect) {
    validate_symbol(symbol);
    constexpr unsigned max_attempts = 3;
    for (unsigned attempt = 1; ; ++attempt) {
        try {
            auto socket = connect(attempt);
            return run_session(*socket, symbol, instrument, attempt);
        } catch (const std::logic_error &) {
            if (attempt == max_attempts)
                throw;
        } catch (const std::runtime_error &) {
            if (attempt == max_attempts)
                throw;
        }
    }
}
} // namespace arb::bybit
