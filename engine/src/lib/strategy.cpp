#include "strategy.hpp"

namespace arb {
std::optional<Intent> FixtureStrategy::on_book(const std::string &symbol, BookView view) {
    if (emitted_ || symbol != intent_.symbol || !view.valid)
        return {};
    if (intent_.side == Side::Buy ? view.ask.price > intent_.price : view.bid.price < intent_.price)
        return {};
    emitted_ = true;
    return intent_;
}
} // namespace arb
