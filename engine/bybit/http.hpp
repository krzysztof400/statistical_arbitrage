#pragma once
#include <string>
#include <vector>

namespace arb::bybit {
struct HttpReply {
    long status;
    std::string body;
};
void initialize_testnet_http();
HttpReply testnet_request(const std::string &path, const std::vector<std::string> &headers,
                          const std::string *post_body);
} // namespace arb::bybit
