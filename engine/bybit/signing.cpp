#include "signing.hpp"
#include <algorithm>
#include <limits>
#include <openssl/hmac.h>
#include <stdexcept>

namespace arb::bybit {
void validate_credentials(std::string_view key, std::string_view secret) {
    if (key.empty() || !std::all_of(key.begin(), key.end(), [](unsigned char ch) {
            return ch >= 33 && ch <= 126;
        }) || secret.empty() || secret.size() > std::numeric_limits<int>::max())
        throw std::invalid_argument("invalid Bybit credentials");
}

std::string hmac_sha256_hex(std::string_view payload, std::string_view secret) {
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
    return signature;
}
} // namespace arb::bybit
