#pragma once
#include "replay.hpp"
#include <string_view>

namespace arb::bybit {
struct RestError : std::runtime_error {
    explicit RestError(Integer value) : std::runtime_error("Bybit retCode " + std::to_string(value)), code(value) {}
    Integer code;
};
std::vector<std::string> signed_rest_headers(const std::string &payload_bytes, const std::string &key,
                                             const std::string &secret, Integer utc_ms);
void validate_symbol(std::string_view symbol);
std::vector<std::string> signed_get_headers(const std::string &query, const std::string &key,
                                            const std::string &secret, Integer utc_ms);
Json::Value rest_result(long http_status, const std::string &body);
Instrument linear_instrument(const Json::Value &result, const std::string &symbol);

struct Snapshot {
    BookUpdate update;
    Integer exchange_time_ns;
};
Snapshot orderbook_snapshot(const Json::Value &result, const std::string &symbol,
                            const Instrument &instrument);
void validate_unified_wallet(const Json::Value &result);
} // namespace arb::bybit
