#include "rest.hpp"
#include <algorithm>
#include <limits>
#include <openssl/hmac.h>

namespace arb::bybit {
namespace {
const Json::Value &field(const Json::Value &object, const char *name, Json::ValueType type) {
    if (!object.isObject() || object[name].type() != type)
        throw std::invalid_argument(std::string("invalid Bybit field: ") + name);
    return object[name];
}

Integer integer(const Json::Value &object, const char *name) {
    if (!object.isObject())
        throw std::invalid_argument(std::string("invalid Bybit integer: ") + name);
    const auto &value = object[name];
    if ((value.type() != Json::intValue && value.type() != Json::uintValue) || !value.isInt64())
        throw std::invalid_argument(std::string("invalid Bybit integer: ") + name);
    return value.asInt64();
}

std::vector<Level> levels(const Json::Value &rows, const Instrument &instrument) {
    std::vector<Level> out;
    out.reserve(rows.size());
    for (const auto &row : rows) {
        if (!row.isArray() || row.size() != 2 || !row[0].isString() || !row[1].isString())
            throw std::invalid_argument("invalid Bybit price level");
        out.push_back({units(row[0].asString(), instrument.tick, 1),
                       units(row[1].asString(), instrument.lot, 1)});
    }
    return out;
}
} // namespace

void validate_symbol(std::string_view symbol) {
    if (symbol.empty() || !std::all_of(symbol.begin(), symbol.end(), [](char ch) {
            return (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9');
        }))
        throw std::invalid_argument("expected an uppercase alphanumeric Bybit symbol");
}

std::vector<std::string> signed_get_headers(const std::string &query, const std::string &key,
                                            const std::string &secret, Integer utc_ms) {
    constexpr auto window = "5000";
    if (key.empty() || !std::all_of(key.begin(), key.end(), [](unsigned char ch) {
            return ch >= 33 && ch <= 126;
        }) || secret.empty() || secret.size() > std::numeric_limits<int>::max() || utc_ms <= 0)
        throw std::invalid_argument("invalid Bybit credentials or UTC time");

    const auto timestamp = std::to_string(utc_ms);
    const auto payload = timestamp + key + window + query;
    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned int length{};
    if (!HMAC(EVP_sha256(), secret.data(), static_cast<int>(secret.size()),
              reinterpret_cast<const unsigned char *>(payload.data()), payload.size(), digest, &length))
        throw std::runtime_error("Bybit HMAC signing failed");
    constexpr auto hex = "0123456789abcdef";
    std::string signature;
    signature.reserve(2 * length);
    for (unsigned int i = 0; i < length; ++i) {
        signature += hex[digest[i] >> 4];
        signature += hex[digest[i] & 15];
    }
    return {"X-BAPI-API-KEY: " + key, "X-BAPI-TIMESTAMP: " + timestamp,
            std::string("X-BAPI-RECV-WINDOW: ") + window, "X-BAPI-SIGN: " + signature};
}

Json::Value rest_result(long http_status, const std::string &body) {
    if (http_status != 200)
        throw std::runtime_error("Bybit HTTP status " + std::to_string(http_status));
    Json::Value envelope;
    try {
        envelope = parse_json(body);
    } catch (const std::invalid_argument &) {
        throw std::invalid_argument("invalid Bybit JSON response");
    }
    auto code = integer(envelope, "retCode");
    if (code != 0)
        throw std::runtime_error("Bybit retCode " + std::to_string(code));
    return field(envelope, "result", Json::objectValue);
}

Instrument linear_instrument(const Json::Value &result, const std::string &symbol) {
    const auto &list = field(result, "list", Json::arrayValue);
    if (result["category"] != "linear" || list.size() != 1)
        throw std::invalid_argument("expected one Bybit linear instrument");
    const auto &row = list[0];
    if (!row.isObject() || row["symbol"] != symbol || row["contractType"] != "LinearPerpetual" ||
        row["status"] != "Trading" || row["quoteCoin"] != "USDT" || row["settleCoin"] != "USDT")
        throw std::invalid_argument("expected the requested trading USDT perpetual");

    const auto &price = field(row, "priceFilter", Json::objectValue);
    const auto &lot = field(row, "lotSizeFilter", Json::objectValue);
    Instrument instrument{decimal(field(price, "tickSize", Json::stringValue).asString()),
                          decimal(field(lot, "qtyStep", Json::stringValue).asString()),
                          decimal(field(lot, "minOrderQty", Json::stringValue).asString()),
                          decimal(field(lot, "minNotionalValue", Json::stringValue).asString()),
                          decimal(field(lot, "maxOrderQty", Json::stringValue).asString())};
    if (instrument.tick <= 0 || instrument.lot <= 0 || instrument.min_quantity <= 0 ||
        instrument.min_notional < 0 || *instrument.max_quantity < instrument.min_quantity)
        throw std::invalid_argument("invalid Bybit instrument limits");
    return instrument;
}

Snapshot orderbook_snapshot(const Json::Value &result, const std::string &symbol,
                            const Instrument &instrument) {
    if (!result.isObject() || result["s"] != symbol)
        throw std::invalid_argument("unexpected Bybit order book symbol");
    auto id = integer(result, "u");
    auto sequence = integer(result, "seq");
    auto time_ms = integer(result, "cts");
    if (id <= 0 || sequence <= 0 || time_ms <= 0)
        throw std::invalid_argument("invalid Bybit order book identity or time");
    const auto time_ns = timestamp_ns(time_ms);
    BookUpdate update{id, sequence, true, {}, {}};
    update.bids = levels(field(result, "b", Json::arrayValue), instrument);
    update.asks = levels(field(result, "a", Json::arrayValue), instrument);
    return {std::move(update), time_ns};
}

void validate_unified_wallet(const Json::Value &result) {
    const auto &list = field(result, "list", Json::arrayValue);
    if (list.size() != 1 || !list[0].isObject() ||
        list[0]["accountType"] != "UNIFIED" || !list[0]["coin"].isArray())
        throw std::invalid_argument("invalid Bybit unified wallet response");
}
} // namespace arb::bybit
