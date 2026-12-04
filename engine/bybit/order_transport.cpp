#include "order_transport.hpp"
#include "rest.hpp"
#include "signing.hpp"
#include <algorithm>
#include <chrono>

namespace arb::bybit {
namespace {
std::string scaled_decimal(Integer units, const Money &step) {
    if (units <= 0 || step <= 0)
        throw std::invalid_argument("invalid Bybit order units");
    Money scaled = units * step;
    std::size_t places = 0;
    while (scaled.get_den() != 1) {
        const auto denominator = scaled.get_den();
        scaled *= 10;
        if (scaled.get_den() == denominator)
            throw std::invalid_argument("Bybit grid has no finite decimal representation");
        ++places;
    }
    auto digits = scaled.get_num().get_str();
    if (places) {
        if (digits.size() <= places)
            digits.insert(0, places + 1 - digits.size(), '0');
        digits.insert(digits.size() - places, ".");
    }
    return digits;
}

bool valid_link_id(const std::string &id) {
    return !id.empty() && id.size() <= 36 && std::all_of(id.begin(), id.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
               c == '-' || c == '_';
    });
}
} // namespace

OrderTransport::OrderTransport(std::string key, std::string secret)
    : OrderTransport(std::move(key), std::move(secret), [](const auto &path, const auto &headers, const auto &body) {
          return testnet_request(path, headers, &body);
      }, [] {
          return std::chrono::duration_cast<std::chrono::milliseconds>(
              std::chrono::system_clock::now().time_since_epoch()).count();
      }) {}

OrderTransport::OrderTransport(std::string key, std::string secret, Post post, std::function<Integer()> utc_ms)
    : key_(std::move(key)), secret_(std::move(secret)), post_(std::move(post)), utc_ms_(std::move(utc_ms)) {
    validate_credentials(key_, secret_);
}

Json::Value OrderTransport::post(const char *path, const Json::Value &body) {
    const auto bytes = compact(body);
    auto headers = signed_rest_headers(bytes, key_, secret_, utc_ms_());
    headers.emplace_back("Content-Type: application/json");
    auto reply = post_(path, headers, bytes);
    return rest_result(reply.status, reply.body);
}

void OrderTransport::dispatch(Command command, const Intent &intent, Execution &owner) {
    const auto &id = intent.id;
    const auto sequence = owner.orders().at(id).command_sequence;
    auto reject = [&] {
        switch (command) {
        case Command::Create: owner.update(id, State::Rejected, 0); break;
        case Command::Amend: owner.amend_ack(id, sequence, false); break;
        case Command::Cancel: owner.cancel_rejected(id, sequence); break;
        }
    };
    Json::Value body;
    try {
        validate_symbol(intent.symbol);
        if (!valid_link_id(id))
            throw std::invalid_argument("invalid Bybit orderLinkId");
        body["category"] = "linear";
        body["symbol"] = intent.symbol;
        body["orderLinkId"] = id;
        if (command != Command::Cancel) {
            const auto &meta = owner.portfolio().instruments().at(intent.symbol);
            body["price"] = scaled_decimal(intent.price, meta.tick);
            body["qty"] = scaled_decimal(intent.lots, meta.lot);
        }
        if (command == Command::Create) {
            body["side"] = intent.side == Side::Buy ? "Buy" : "Sell";
            body["orderType"] = "Limit";
            body["timeInForce"] = "IOC";
            body["positionIdx"] = 0;
            body["reduceOnly"] = intent.reduce_only;
        }
    } catch (const std::invalid_argument &) {
        reject();
        return;
    }
    const char *path = command == Command::Create ? "/v5/order/create" :
                       command == Command::Amend ? "/v5/order/amend" : "/v5/order/cancel";
    try {
        const auto result = post(path, body);
        if (!result["orderId"].isString() || result["orderId"].asString().empty() || result["orderLinkId"] != id)
            throw std::runtime_error("uncorrelated Bybit order acknowledgment");
        // Bybit acknowledges admission. Private events confirm the exchange state.
    } catch (const RestError &error) {
        // Parameter, price, balance and quantity refusals are definite command failures.
        // Duplicate IDs, missing orders, timeouts and unclassified codes require reconciliation.
        if (error.code != 10001 && error.code != 110003 && error.code != 110007 && error.code != 110017)
            throw;
        reject();
    }
}

void OrderTransport::send(const Intent &intent, BookView, Execution &owner) {
    dispatch(Command::Create, intent, owner);
}
void OrderTransport::amend(const Intent &replacement, Execution &owner) {
    dispatch(Command::Amend, replacement, owner);
}
void OrderTransport::cancel(const std::string &id, Execution &owner) {
    dispatch(Command::Cancel, owner.orders().at(id).intent, owner);
}
void OrderTransport::cancel_all(const std::string &symbol, Execution &owner) {
    validate_symbol(symbol);
    if (!owner.portfolio().instruments().contains(symbol))
        throw std::invalid_argument("unknown Bybit cancel-all symbol");
    Json::Value body;
    body["category"] = "linear";
    body["symbol"] = symbol;
    owner.disconnect("cancel_all_requires_reconciliation");
    const auto result = post("/v5/order/cancel-all", body);
    if (result["success"] != "1" || !result["list"].isArray())
        throw std::runtime_error("invalid Bybit cancel-all acknowledgment");
}
} // namespace arb::bybit
