#pragma once
#include "build_config.hpp"
#include "legacy_spsc.hpp"
#include <condition_variable>
#include <mutex>
#include <thread>
#include <type_traits>

namespace arb {
inline void wait_hint() {
#ifdef ARB_WAIT_yield
    std::this_thread::yield();
#elif defined(ARB_WAIT_pause) && (defined(__x86_64__) || defined(__i386__))
    __builtin_ia32_pause();
#elif defined(ARB_WAIT_pause) && defined(__aarch64__)
    asm volatile("yield");
#else
    std::atomic_signal_fence(std::memory_order_seq_cst);
#endif
}

// Exactly one producer (including close) and one consumer. Failed push retains value.
template <class T, std::size_t N> class Spsc {
    static_assert(std::has_single_bit(N) && std::is_nothrow_move_assignable_v<T>);
#ifdef ARB_ORDER_seq_cst
    static constexpr auto local = std::memory_order_seq_cst, acquire = local, release = local;
#else
    static constexpr auto local = std::memory_order_relaxed, acquire = std::memory_order_acquire,
                          release = std::memory_order_release;
#endif
    struct alignas(ARB_QUEUE_ALIGN) Cursor {
        std::atomic<std::uint64_t> published;
        std::uint64_t remote;
    };
    static_assert(alignof(Cursor) == ARB_QUEUE_ALIGN);
    Cursor writer_, reader_;
    std::atomic<bool> closed_{false};
    std::array<T, N> slots_{};
    static std::size_t slot(std::uint64_t index) {
        if constexpr (ARB_MASK_INDEX)
            return index & (N - 1);
        return index % N;
    }

  public:
    explicit Spsc(std::uint64_t start = 0) : writer_{start, start}, reader_{start, start} {}
    bool try_push(T &&value) {
        if (closed_.load(local))
            return false;
        auto w = writer_.published.load(local);
        if (!ARB_CACHED_INDICES || w - writer_.remote == N) {
            writer_.remote = reader_.published.load(acquire);
            if (w - writer_.remote == N)
                return false;
        }
        slots_[slot(w)] = std::move(value);
        writer_.published.store(w + 1, release);
        return true;
    }
    bool try_pop(T &value) {
        auto r = reader_.published.load(local);
        if (!ARB_CACHED_INDICES || r == reader_.remote) {
            reader_.remote = writer_.published.load(acquire);
            if (r == reader_.remote)
                return false;
        }
        value = std::move(slots_[slot(r)]);
        reader_.published.store(r + 1, release);
        return true;
    }
    void close() { closed_.store(true, release); }
    bool closed() const { return closed_.load(acquire); }
};

template <class T, std::size_t N> class MutexQueue {
    static_assert(std::has_single_bit(N));
    mutable std::mutex mutex_;
    std::condition_variable ready_;
    std::array<T, N> slots_{};
    std::uint64_t write_, read_;
    bool closed_{};
    bool pop(T &value) {
        if (read_ == write_)
            return false;
        value = std::move(slots_[read_++ & (N - 1)]);
        return true;
    }

  public:
    explicit MutexQueue(std::uint64_t start = 0) : write_(start), read_(start) {}
    bool try_push(T &&value) {
        std::lock_guard lock(mutex_);
        if (closed_ || write_ - read_ == N)
            return false;
        slots_[write_++ & (N - 1)] = std::move(value);
        ready_.notify_one();
        return true;
    }
    bool try_pop(T &value) {
        std::lock_guard lock(mutex_);
        return pop(value);
    }
    bool closed() const {
        std::lock_guard lock(mutex_);
        return closed_;
    }
    void close() {
        std::lock_guard lock(mutex_);
        closed_ = true;
        ready_.notify_one();
    }
    bool wait_pop(T &value) {
        std::unique_lock lock(mutex_);
        ready_.wait(lock, [&] { return read_ != write_ || closed_; });
        return pop(value);
    }
};

#ifdef ARB_IMPL_mutex
template <class T, std::size_t N> using Queue = MutexQueue<T, N>;
#elif defined(ARB_IMPL_legacy_spsc)
template <class T, std::size_t N> using Queue = LegacySpsc<T, N>;
#else
template <class T, std::size_t N> using Queue = Spsc<T, N>;
#endif

template <class Q, class T> bool receive(Q &queue, T &value) {
    if constexpr (requires { queue.wait_pop(value); })
        return queue.wait_pop(value);
    while (!queue.try_pop(value)) {
        // Observe close before the final empty check so the last publication is visible.
        if (queue.closed())
            return queue.try_pop(value);
        wait_hint();
    }
    return true;
}
} // namespace arb
