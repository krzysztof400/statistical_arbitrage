#include "build_info.hpp"
#include "build_identity.hpp"
#include "replay.hpp"
#include <atomic>
namespace arb {
Json::Value build_info() {
    auto info = parse_json(build_manifest);
    info["uint64_always_lock_free"] = std::atomic<std::uint64_t>::is_always_lock_free;
    info["bool_always_lock_free"] = std::atomic<bool>::is_always_lock_free;
    return info;
}
} // namespace arb
