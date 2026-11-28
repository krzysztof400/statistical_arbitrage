#pragma once
#include "domain.hpp"
#include <json/json.h>
#include <filesystem>

namespace arb {
Json::Value load_json(const std::filesystem::path &path);
Json::Value parse_json(const std::string &text);
std::string compact(const Json::Value &value);
Instruments read_instruments(const Json::Value &metadata);
struct ReplayError : std::runtime_error {
    Json::Value source;
    ReplayError(const std::string &code, Json::Value at)
        : std::runtime_error(code), source(std::move(at)) {}
};
struct Replay {
    Json::Value events{Json::arrayValue};
    std::size_t duplicates{};
};
// Input uses the v1 manifest's explicit logical source and session coordinates.
Replay normalize(const Json::Value &manifest, const Instruments &instruments);
BookUpdate book_update(const Json::Value &normalized_payload);
} // namespace arb
