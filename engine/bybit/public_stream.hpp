#pragma once
#include "stream_socket.hpp"

namespace arb::bybit {
struct PublicBookResult {
    BookView view;
    Integer update_id{};
    Integer sequence{};
    unsigned attempts{};
};

PublicBookResult probe_public_book(
    const std::string &symbol, const Instrument &instrument,
    const StreamConnector &connect);
PublicBookResult probe_testnet_stream(const std::string &symbol, const Instrument &instrument);
} // namespace arb::bybit
