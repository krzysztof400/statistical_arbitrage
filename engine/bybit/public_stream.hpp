#pragma once
#include "domain.hpp"
#include <chrono>
#include <functional>
#include <memory>

namespace arb::bybit {
class PublicSocket {
  public:
    using Clock = std::chrono::steady_clock;
    virtual ~PublicSocket() = default;
    virtual void send(const std::string &message) = 0;
    // Returns no message at the deadline. Connection loss raises an error.
    virtual std::optional<std::string> receive_until(Clock::time_point deadline) = 0;
};

struct PublicBookResult {
    BookView view;
    Integer update_id{};
    Integer sequence{};
    unsigned attempts{};
};

PublicBookResult probe_public_book(
    const std::string &symbol, const Instrument &instrument,
    const std::function<std::unique_ptr<PublicSocket>(unsigned attempt)> &connect);
PublicBookResult probe_testnet_stream(const std::string &symbol, const Instrument &instrument);
} // namespace arb::bybit
