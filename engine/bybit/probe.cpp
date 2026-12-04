#include "rest.hpp"
#include "private_stream.hpp"
#include "public_stream.hpp"
#include <chrono>
#include <cstdlib>
#include <curl/curl.h>
#include <iostream>
#include <memory>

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

Json::Value get(const std::string &path, const std::string &query,
                const std::vector<std::string> &headers = {}) {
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
    const auto url = origin + path + '?' + query;
    std::string body;
    set(CURLOPT_URL, url.c_str());
    set(CURLOPT_PROTOCOLS_STR, "https");
    set(CURLOPT_FOLLOWLOCATION, 0L);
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
    return arb::bybit::rest_result(http_status, body);
}

Json::Value level_json(arb::Level level) {
    Json::Value out;
    out["price_ticks"] = Json::Int64(level.price);
    out["size_lots"] = Json::Int64(level.lots);
    return out;
}
} // namespace

int main(int argc, char **argv) {
    const bool private_stream = argc == 2 && std::string_view(argv[1]) == "--private-stream";
    const bool wallet = argc == 3 && std::string_view(argv[2]) == "--wallet";
    const bool stream = argc == 3 && std::string_view(argv[2]) == "--stream";
    if (argc != 2 && !wallet && !stream) {
        std::cerr << "usage: bybit_testnet SYMBOL [--wallet | --stream]\n"
                     "       bybit_testnet --private-stream\n";
        return 2;
    }
    try {
        const bool authenticated = wallet || private_stream;
        const auto *key = authenticated ? std::getenv("BYBIT_TESTNET_API_KEY") : nullptr;
        const auto *secret = authenticated ? std::getenv("BYBIT_TESTNET_API_SECRET") : nullptr;
        if (authenticated && (!key || !*key || !secret || !*secret))
            throw std::invalid_argument("set BYBIT_TESTNET_API_KEY and BYBIT_TESTNET_API_SECRET for authenticated probes");

        CurlRuntime curl;
        if (private_stream) {
            const auto result = arb::bybit::probe_testnet_private_stream(key, secret);
            Json::Value output;
            output["private_stream_access"] = true;
            output["websocket_attempts"] = result.attempts;
            for (const auto &[topic, rows] : result.rows_by_topic)
                output["rows_by_topic"][topic] = Json::UInt64(rows);
            std::cout << arb::compact(output) << '\n';
            return 0;
        }

        const std::string symbol = argv[1];
        arb::bybit::validate_symbol(symbol);
        const auto query = "category=linear&symbol=" + symbol;
        const auto instrument = arb::bybit::linear_instrument(get("/v5/market/instruments-info", query), symbol);
        Json::Value output;
        output["symbol"] = symbol;
        output["tick_size"] = instrument.tick.get_str();
        output["qty_step"] = instrument.lot.get_str();
        arb::bybit::PublicBookResult book;
        if (stream) {
            book = arb::bybit::probe_testnet_stream(symbol, instrument);
            output["websocket_attempts"] = book.attempts;
        } else {
            const auto snapshot = arb::bybit::orderbook_snapshot(
                get("/v5/market/orderbook", query + "&limit=50"), symbol, instrument);
            book = {arb::Book{}.apply(snapshot.update, snapshot.exchange_time_ns),
                    snapshot.update.id, snapshot.update.sequence};
            if (!book.view.valid)
                throw std::runtime_error("Bybit returned an invalid order book snapshot");
        }
        output["exchange_time_ns"] = Json::Int64(book.view.time);
        output["update_id"] = Json::Int64(book.update_id);
        output["sequence"] = Json::Int64(book.sequence);
        output["bid"] = level_json(book.view.bid);
        output["ask"] = level_json(book.view.ask);
        if (wallet) {
            const std::string wallet_query = "accountType=UNIFIED";
            const auto utc_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                std::chrono::system_clock::now().time_since_epoch()).count();
            arb::bybit::validate_unified_wallet(get("/v5/account/wallet-balance", wallet_query,
                arb::bybit::signed_get_headers(wallet_query, key, secret, utc_ms)));
            output["wallet_access"] = true;
        }
        std::cout << arb::compact(output) << '\n';
        return 0;
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
