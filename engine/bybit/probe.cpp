#include "rest.hpp"
#include "private_stream.hpp"
#include "public_stream.hpp"
#include <chrono>
#include <cstdlib>
#include "http.hpp"
#include <iostream>

namespace {
Json::Value get(const std::string &path, const std::string &query,
                const std::vector<std::string> &headers = {}) {
    const auto reply = arb::bybit::testnet_request(path + '?' + query, headers, nullptr);
    return arb::bybit::rest_result(reply.status, reply.body);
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

        arb::bybit::initialize_testnet_http();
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
