#include "queue.hpp"
#include <catch2/catch_test_macros.hpp>
#include <limits>
#include <memory>

using namespace arb;
TEST_CASE("Selected queue retains FIFO and ownership across full, unsigned wrap and close") {
    Queue<std::unique_ptr<int>, 4> q(UINT64_MAX - 1);
    std::unique_ptr<int> value;
    REQUIRE_FALSE(q.try_pop(value));
    for (int i = 0; i < 4; ++i)
        REQUIRE(q.try_push(std::make_unique<int>(i)));
    auto extra = std::make_unique<int>(4);
    REQUIRE_FALSE(q.try_push(std::move(extra)));
    REQUIRE(*extra == 4);
    REQUIRE(q.try_pop(value));
    REQUIRE(*value == 0);
    REQUIRE(q.try_push(std::move(extra)));
    q.close();
    q.close();
    REQUIRE_FALSE(q.try_push(std::make_unique<int>(5)));
    for (int i = 1; i <= 4; ++i) {
        REQUIRE(receive(q, value));
        REQUIRE(*value == i);
    }
    REQUIRE_FALSE(receive(q, value));
}
TEST_CASE("Imbalanced producer and consumer transfer every sequence exactly once") {
    Queue<std::uint64_t, 16> q(UINT64_MAX - 25);
    constexpr std::uint64_t total = 250000;
    std::thread producer([&] {
        for (std::uint64_t i = 0; i < total; ++i) {
            auto value = i;
            while (!q.try_push(std::move(value)))
                wait_hint();
            if (i % 67 == 0)
                std::this_thread::yield();
        }
        q.close();
    });
    std::uint64_t expected = 0, value{};
    bool ordered = true;
    while (receive(q, value)) {
        ordered &= value == expected++;
        if (expected % 17 == 0)
            std::this_thread::yield();
    }
    producer.join();
    REQUIRE(ordered);
    REQUIRE(expected == total);
}
TEST_CASE("Closing an empty channel releases waiting consumer") {
    Queue<int, 2> q;
    bool received = true;
    std::thread reader([&] {
        int value;
        received = receive(q, value);
    });
    q.close();
    reader.join();
    REQUIRE_FALSE(received);
}
