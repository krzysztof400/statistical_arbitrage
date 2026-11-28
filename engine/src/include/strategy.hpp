#pragma once
#include "execution.hpp"

namespace arb {
class Strategy {
  public:
    virtual ~Strategy() = default;
    virtual std::optional<Intent> on_book(const std::string &symbol, BookView view) = 0;
};
// A single price-capped fixture order for testing the path from book to account.
class FixtureStrategy final : public Strategy {
    Intent intent_;
    bool emitted_{};

  public:
    explicit FixtureStrategy(Intent intent) : intent_(std::move(intent)) {}
    std::optional<Intent> on_book(const std::string &symbol, BookView view) override;
};
} // namespace arb
