#pragma once
#include "stream_socket.hpp"

namespace arb::bybit {
struct PrivateStreamResult {
    std::map<std::string, std::uint64_t> rows_by_topic;
    unsigned attempts{};
};

PrivateStreamResult probe_private_stream(const std::string &key, const std::string &secret,
                                         const StreamConnector &connect,
                                         const std::function<Integer()> &utc_ms);
PrivateStreamResult probe_testnet_private_stream(const std::string &key, const std::string &secret);
} // namespace arb::bybit
