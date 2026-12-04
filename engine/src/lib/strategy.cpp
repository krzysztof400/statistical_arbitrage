#include "strategy.hpp"
namespace arb {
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
} // namespace arb
