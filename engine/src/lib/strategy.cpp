#include "strategy.hpp"
#include <algorithm>
#include <limits>

namespace arb {
namespace {
Integer until(Integer now, Integer duration) {
    return now + std::min(duration, std::numeric_limits<Integer>::max() - now);
}

std::array<Integer, 2> pair_size(const PairConfig &config, const std::array<Instrument, 2> &meta,
                                 const Limits &limits) {
    constexpr auto max_integer = std::numeric_limits<Integer>::max();
    Money raw = config.lots_a * meta[0].lot * config.hedge_ratio / meta[1].lot;
    if (config.lots_a <= 0 || raw < 1 || raw >= Money(max_integer) + 1)
        throw std::invalid_argument("invalid fixed-pair hedge size");
    mpz_class floored = raw.get_num() / raw.get_den();
    std::array<Integer, 2> sizes{config.lots_a, floored.get_si()};
    for (std::size_t leg = 0; leg < sizes.size(); ++leg) {
        Money quantity = sizes[leg] * meta[leg].lot;
        if (sizes[leg] > limits.max_order || sizes[leg] > limits.max_position ||
            quantity < meta[leg].min_quantity || (meta[leg].max_quantity && quantity > *meta[leg].max_quantity))
            throw std::invalid_argument("fixed-pair size exceeds quantity limits");
    }
    return sizes;
}
} // namespace

std::optional<Intent> FixtureStrategy::on_book(const std::string &symbol, BookView view) {
    if (symbol != intent_.symbol)
        return {};
    latest_ = view;
    return wait_for_timer_ ? std::nullopt : decide(view);
}
std::optional<Intent> FixtureStrategy::on_timer(Integer) {
    return wait_for_timer_ ? decide(latest_) : std::nullopt;
}
std::optional<Intent> FixtureStrategy::decide(BookView view) {
    if (emitted_ || !view.valid)
        return {};
    if (require_cross_ && (intent_.side == Side::Buy ? view.ask.price > intent_.price : view.bid.price < intent_.price))
        return {};
    emitted_ = true;
    return intent_;
}

FixedPairStrategy::FixedPairStrategy(PairConfig config, const Instruments &instruments, const Limits &limits)
    : config_(std::move(config)),
      instruments_{instruments.at(config_.symbols[0]), instruments.at(config_.symbols[1])},
      size_(pair_size(config_, instruments_, limits)) {
    if (config_.symbols[0] == config_.symbols[1] || config_.hedge_ratio <= 0 || config_.exit_threshold < 0 ||
        config_.entry_threshold <= config_.exit_threshold || config_.max_book_age_ns < 0 ||
        config_.max_book_age_ns > limits.max_age_ns || config_.warmup_ns < 0 ||
        config_.evaluation_interval_ns <= 0 || config_.unwind_timeout_ns <= 0)
        throw std::invalid_argument("invalid fixed-pair strategy parameters");
}

std::optional<Intent> FixedPairStrategy::on_book(const std::string &symbol, BookView view) {
    for (std::size_t leg = 0; leg < books_.size(); ++leg)
        if (config_.symbols[leg] == symbol)
            books_[leg] = view;
    return {};
}

void FixedPairStrategy::invalidate() {
    books_ = {};
    fresh_since_.reset();
    fresh_until_.reset();
}

bool FixedPairStrategy::fresh(Integer now) const {
    return std::all_of(books_.begin(), books_.end(), [&](const BookView &book) {
        return book.valid && now >= book.time && now - book.time <= config_.max_book_age_ns;
    });
}

std::vector<Intent> FixedPairStrategy::batch(const std::array<Integer, 2> &lots, bool reduce_only) {
    std::vector<Intent> intents;
    for (std::size_t leg = 0; leg < lots.size(); ++leg) {
        if (!lots[leg])
            continue;
        bool buy = lots[leg] > 0;
        auto id = "pair-" + std::to_string(++sequence_);
        intents.push_back({id, config_.symbols[leg], buy ? Side::Buy : Side::Sell,
                           buy ? books_[leg].ask.price : books_[leg].bid.price,
                           buy ? lots[leg] : -lots[leg], reduce_only});
        pending_.push_back(std::move(id));
    }
    return intents;
}

std::vector<Intent> FixedPairStrategy::on_progress(Integer now, bool book_event, bool trading, StrategyAccount account) {
    if (last_observation_) {
        if (now < *last_observation_)
            throw std::invalid_argument("fixed-pair clock regression");
        auto covered = fresh_until_ ? std::clamp(*fresh_until_, *last_observation_, now) : *last_observation_;
        invalid_or_stale_ns_ += now - covered;
    }
    if (book_event || last_observation_)
        last_observation_ = now;
    if (!fresh_until_ || now > *fresh_until_)
        fresh_since_.reset();
    if (fresh(now)) {
        if (!fresh_since_)
            fresh_since_ = now;
        fresh_until_ = until(std::min(books_[0].time, books_[1].time), config_.max_book_age_ns);
    } else {
        fresh_since_.reset();
        fresh_until_.reset();
    }

    if (std::any_of(pending_.begin(), pending_.end(), [&](const auto &id) { return !account.settled(id); }))
        return {};
    pending_.clear();
    std::array<Integer, 2> position{account.lots(config_.symbols[0]), account.lots(config_.symbols[1])};
    const std::array<Integer, 2> flat{};
    if (phase_ == Phase::Entering || phase_ == Phase::Exiting) {
        if (position == target_)
            phase_ = (phase_ == Phase::Entering) ? Phase::Open : Phase::Flat;
        else {
            ++incomplete_batches_;
            phase_ = Phase::Unwinding;
            deadline_ = until(now, config_.unwind_timeout_ns);
        }
    }
    if (phase_ == Phase::Unwinding) {
        if (position == flat || now >= *deadline_) {
            phase_ = Phase::Halted;
            return {};
        }
        if (!trading || !fresh_since_ ||
            (last_unwind_ && (!book_event || now - *last_unwind_ < config_.evaluation_interval_ns)))
            return {};
        last_unwind_ = now;
        ++unwind_attempts_;
        return batch({-position[0], -position[1]}, true);
    }
    if (!trading || !book_event || phase_ == Phase::Halted || !fresh_since_ ||
        now - *fresh_since_ < config_.warmup_ns ||
        (last_evaluation_ && now - *last_evaluation_ < config_.evaluation_interval_ns))
        return {};
    last_evaluation_ = now;
    if (!evaluation_start_)
        evaluation_start_ = now;
    Money mid_a = (Money(books_[0].bid.price) + books_[0].ask.price) * instruments_[0].tick / 2;
    Money mid_b = (Money(books_[1].bid.price) + books_[1].ask.price) * instruments_[1].tick / 2;
    Money spread = mid_a - config_.hedge_ratio * mid_b - config_.center;
    if (phase_ == Phase::Open) {
        if (position[0] > 0 ? spread < -config_.exit_threshold : spread > config_.exit_threshold)
            return {};
        phase_ = Phase::Exiting;
        target_ = flat;
        return batch({-position[0], -position[1]}, true);
    }
    if (spread > -config_.entry_threshold && spread < config_.entry_threshold)
        return {};
    Integer direction = spread < 0 ? 1 : -1;
    phase_ = Phase::Entering;
    target_ = {direction * size_[0], -direction * size_[1]};
    return batch(target_, false);
}

std::optional<PairStatus> FixedPairStrategy::pair_status() const {
    const char *phase = "";
    switch (phase_) {
    case Phase::Flat: phase = "flat"; break;
    case Phase::Entering: phase = "entering"; break;
    case Phase::Open: phase = "open"; break;
    case Phase::Exiting: phase = "exiting"; break;
    case Phase::Unwinding: phase = "unwinding"; break;
    case Phase::Halted: phase = "halted"; break;
    }
    return PairStatus{phase, evaluation_start_, deadline_, incomplete_batches_, unwind_attempts_, invalid_or_stale_ns_};
}
} // namespace arb
