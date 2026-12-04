#pragma once
#include "replay.hpp"

namespace arb::bybit::wire {
BookUpdate book_update(const Json::Value &data, const std::string &symbol,
                       const Instrument &instrument, bool snapshot);
Integer book_time_ns(const Json::Value &message);
} // namespace arb::bybit::wire
