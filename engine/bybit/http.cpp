#include "http.hpp"
#include <curl/curl.h>
#include <memory>
#include <stdexcept>

namespace arb::bybit {
namespace {
constexpr auto origin = "https://api-testnet.bybit.com";
constexpr std::size_t response_limit = 1024 * 1024;

struct CurlRuntime {
    CurlRuntime() {
        if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK)
            throw std::runtime_error("unable to initialize libcurl");
    }
    ~CurlRuntime() { curl_global_cleanup(); }
};

std::size_t append_response(char *data, std::size_t size, std::size_t count, void *target) {
    // libcurl passes size = 1 for the write callback.
    auto &body = *static_cast<std::string *>(target);
    auto bytes = size * count;
    if (bytes > response_limit - body.size())
        return 0;
    try {
        body.append(data, bytes);
    } catch (...) {
        return 0;
    }
    return bytes;
}

} // namespace

void initialize_testnet_http() {
    static CurlRuntime runtime;
}

HttpReply testnet_request(const std::string &path, const std::vector<std::string> &headers,
                          const std::string *post_body) {
    initialize_testnet_http();
    if (!path.starts_with('/'))
        throw std::invalid_argument("invalid Bybit REST path");
    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> handle(curl_easy_init(), curl_easy_cleanup);
    if (!handle)
        throw std::runtime_error("unable to create a Bybit request");
    std::unique_ptr<curl_slist, decltype(&curl_slist_free_all)> list(nullptr, curl_slist_free_all);
    for (const auto &header : headers) {
        auto *next = curl_slist_append(list.get(), header.c_str());
        if (!next)
            throw std::runtime_error("unable to build Bybit request headers");
        list.release();
        list.reset(next);
    }
    auto set = [&](CURLoption option, auto value) {
        if (curl_easy_setopt(handle.get(), option, value) != CURLE_OK)
            throw std::runtime_error("unable to configure Bybit request");
    };
    const auto url = origin + path;
    std::string body;
    set(CURLOPT_URL, url.c_str());
    set(CURLOPT_PROTOCOLS_STR, "https");
    set(CURLOPT_FOLLOWLOCATION, 0L);
    if (post_body) {
        set(CURLOPT_POSTFIELDSIZE_LARGE, static_cast<curl_off_t>(post_body->size()));
        set(CURLOPT_POSTFIELDS, post_body->c_str());
    }
    set(CURLOPT_HTTPHEADER, list.get());
    set(CURLOPT_CONNECTTIMEOUT_MS, 3000L);
    set(CURLOPT_TIMEOUT_MS, 10000L);
    set(CURLOPT_WRITEFUNCTION, append_response);
    set(CURLOPT_WRITEDATA, &body);
    const auto status = curl_easy_perform(handle.get());
    if (status != CURLE_OK)
        throw std::runtime_error("Bybit transport: " + std::string(curl_easy_strerror(status)));
    long http_status{};
    if (curl_easy_getinfo(handle.get(), CURLINFO_RESPONSE_CODE, &http_status) != CURLE_OK)
        throw std::runtime_error("unable to read Bybit HTTP status");
    return {http_status, std::move(body)};
}
} // namespace arb::bybit
