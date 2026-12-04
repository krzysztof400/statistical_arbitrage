#pragma once
#include "execution.hpp"

namespace arb {
class Strategy {
  public:
    virtual ~Strategy() = default;
    virtual std::optional<Intent> on_timer(Integer) { return {}; }
    virtual std::optional<Intent> on_book(const std::string &symbol, BookView view) = 0;
};
// A single price-capped fixture order for testing the path from book to account.
class FixtureStrategy final : public Strategy {
    Intent intent_;
    bool emitted_{};
    bool wait_for_timer_{};
    bool require_cross_;
    BookView latest_;
    std::optional<Intent> decide(BookView view);

  public:
    explicit FixtureStrategy(Intent intent, bool wait_for_timer = false, bool require_cross = true)
        : intent_(std::move(intent)), wait_for_timer_(wait_for_timer), require_cross_(require_cross) {}
    std::optional<Intent> on_timer(Integer) override;
    std::optional<Intent> on_book(const std::string &symbol, BookView view) override;
};
} // namespace arb
