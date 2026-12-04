#pragma once
#include "replay.hpp"
#include <chrono>
#include <functional>
#include <memory>

namespace arb::bybit {
class StreamSocket {
  public:
    using Clock = std::chrono::steady_clock;
    virtual ~StreamSocket() = default;
    virtual void send(const std::string &message) = 0;
    // Returns no message at the deadline. Connection loss raises an error.
    virtual std::optional<std::string> receive_until(Clock::time_point deadline) = 0;
};

using StreamConnector = std::function<std::unique_ptr<StreamSocket>(unsigned attempt)>;
enum class TestnetStream { PublicLinear, Private };

StreamConnector testnet_connector(TestnetStream stream);
Json::Value parse_stream_message(const std::string &text);
bool matches_stream_request(const Json::Value &message, const char *request_id);
} // namespace arb::bybit
