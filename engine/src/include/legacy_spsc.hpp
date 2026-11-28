#pragma once
#include <array>
#include <atomic>
#include <bit>
#include <cstdint>
#include <utility>

namespace arb {
// Frozen reference algorithm. Its file digest identifies the baseline in each manifest.
template <class T, std::size_t N> class LegacySpsc {
    static_assert(std::has_single_bit(N));
    alignas(64) std::atomic<std::uint64_t> write_{0};
    alignas(64) std::atomic<std::uint64_t> read_{0};
    std::array<T, N> slots_{};
    std::atomic<bool> closed_{false};

  public:
    explicit LegacySpsc(std::uint64_t start = 0) : write_(start), read_(start) {}
    bool try_push(T &&value) {
        auto w = write_.load(std::memory_order_relaxed);
        if (closed_.load(std::memory_order_relaxed) || w - read_.load(std::memory_order_acquire) == N)
            return false;
        slots_[w & (N - 1)] = std::move(value);
        write_.store(w + 1, std::memory_order_release);
        return true;
    }
    bool try_pop(T &value) {
        auto r = read_.load(std::memory_order_relaxed);
        if (r == write_.load(std::memory_order_acquire))
            return false;
        value = std::move(slots_[r & (N - 1)]);
        read_.store(r + 1, std::memory_order_release);
        return true;
    }
    void close() { closed_.store(true, std::memory_order_release); }
    bool closed() const { return closed_.load(std::memory_order_acquire); }
};
} // namespace arb
