#pragma once
#include "execution.hpp"
#include <array>

namespace arb {
class StrategyAccount {
    const Execution &owner_;

  public:
    explicit StrategyAccount(const Execution &owner) : owner_(owner) {}
    Integer lots(const std::string &symbol) const { return owner_.portfolio().position(symbol).lots; }
    // An intent absent after batch dispatch was rejected by the local gateway.
    bool settled(const std::string &id) const {
        auto it = owner_.orders().find(id);
        return it == owner_.orders().end() || terminal(it->second.state);
    }
};

struct PairStatus {
    std::string phase;
    std::optional<Integer> evaluation_start_ns, unwind_deadline_ns;
    std::uint64_t incomplete_batches{}, unwind_attempts{};
    Integer invalid_or_stale_ns{};
};

class Strategy {
  public:
    virtual ~Strategy() = default;
    virtual std::optional<Intent> on_timer(Integer) { return {}; }
    virtual std::optional<Intent> on_book(const std::string &symbol, BookView view) = 0;
    virtual std::vector<Intent> on_progress(Integer, bool, bool, StrategyAccount) { return {}; }
    virtual void invalidate() {}
    virtual std::optional<PairStatus> pair_status() const { return {}; }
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

struct PairConfig {
    std::array<std::string, 2> symbols;
    Money hedge_ratio, center, entry_threshold, exit_threshold;
    Integer lots_a, max_book_age_ns, warmup_ns, evaluation_interval_ns, unwind_timeout_ns;
};

class FixedPairStrategy final : public Strategy {
    enum class Phase { Flat, Entering, Open, Exiting, Unwinding, Halted };
    const PairConfig config_;
    const std::array<Instrument, 2> instruments_;
    const std::array<Integer, 2> size_;
    std::array<BookView, 2> books_;
    std::array<Integer, 2> target_{};
    std::vector<std::string> pending_;
    std::optional<Integer> fresh_since_, fresh_until_, last_observation_, evaluation_start_,
        last_evaluation_, last_unwind_, deadline_;
    Integer invalid_or_stale_ns_{};
    Phase phase_{Phase::Flat};
    std::uint64_t sequence_{}, incomplete_batches_{}, unwind_attempts_{};

    bool fresh(Integer now) const;
    std::vector<Intent> batch(const std::array<Integer, 2> &lots, bool reduce_only);

  public:
    FixedPairStrategy(PairConfig config, const Instruments &instruments, const Limits &limits);
    std::optional<Intent> on_book(const std::string &symbol, BookView view) override;
    std::vector<Intent> on_progress(Integer now, bool book_event, bool trading, StrategyAccount account) override;
    void invalidate() override;
    std::optional<PairStatus> pair_status() const override;
};
} // namespace arb
