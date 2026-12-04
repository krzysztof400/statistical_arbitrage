#pragma once
#include <string>
#include <string_view>

namespace arb::bybit {
void validate_credentials(std::string_view key, std::string_view secret);
std::string hmac_sha256_hex(std::string_view payload, std::string_view secret);
} // namespace arb::bybit
