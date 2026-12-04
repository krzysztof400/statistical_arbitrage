#include "paper.hpp"

namespace arb {
void PaperTransport::observe(const Market &event, BookView view) {
    if (!view.valid || event.update.snapshot || event.update.id == 1) {
        std::erase_if(consumed_, [&](const auto &row) { return std::get<0>(row.first) == event.symbol; });
    } else {
        for (auto level : event.update.asks)
            consumed_.erase({event.symbol, Side::Buy, level.price});
        for (auto level : event.update.bids)
            consumed_.erase({event.symbol, Side::Sell, level.price});
    }
}
void PaperTransport::cancel(const std::string &id, Execution &feedback) {
    feedback.update(id, State::Cancelled, feedback.orders().at(id).filled);
}
void PaperTransport::amend(const Intent &replacement, Execution &feedback) {
    feedback.amend_ack(replacement.id, feedback.command_sequence(), true);
}
void PaperTransport::send(const Intent &i, BookView v, Execution &execution) {
    execution.update(i.id, State::New, 0);
    auto level = i.side == Side::Buy ? v.ask : v.bid;
    Integer filled = 0;
    if (v.valid && (i.side == Side::Buy ? level.price <= i.price : level.price >= i.price)) {
        auto &used = consumed_[{i.symbol, i.side, level.price}];
        filled = std::min(i.lots, level.lots - used);
        used += filled;
        if (filled)
            execution.fill({i.id + "/paper/1", i.id, level.price, filled, false});
    }
    if (filled < i.lots)
        execution.update(i.id, State::Cancelled, filled);
}
void Session::fault(const std::string &reason) {
    books_.clear();
    strategy_.invalidate();
    transport_.reset();
    execution_.disconnect(reason);
}
void Session::create(const Intent &intent, Integer now) {
    auto decision = execution_.submit(intent, now);
    if (!decision.accepted) {
        last_reject_ = decision.reason;
        create_rejections_.emplace_back(intent.id, decision.reason);
        return;
    }
    try {
        transport_.send(intent, books_.at(intent.symbol).view(), execution_);
    } catch (...) {
        execution_.uncertain(intent.id);
    }
}
void Session::handle(Input input, std::stop_token stop, std::optional<Integer> feedback_time, bool trading) {
    auto faults = execution_.counters().faults;
    auto now = feedback_time;
    bool book_event = false;
    create_rejections_.clear();
    std::visit(
        [&](auto &&event) {
            using T = std::decay_t<decltype(event)>;
            if constexpr (std::is_same_v<T, CreateRequest> || std::is_same_v<T, CancelRequest> ||
                          std::is_same_v<T, AmendRequest>) {
                if (stop.stop_requested()) {
                    ++suppressed_;
                    last_reject_ = "admission_closed";
                    return;
                }
            }
            if constexpr (std::is_same_v<T, Market>) {
                now = event.time;
                book_event = true;
                if (execution_.health() != Health::Ready)
                    return;
                if (!execution_.portfolio().instruments().contains(event.symbol)) {
                    fault("unknown_symbol");
                    return;
                }
                auto view = books_[event.symbol].apply(event.update, event.exchange_time.value_or(event.time));
                execution_.book(event.symbol, view);
                transport_.observe(event, view);
                if (stop.stop_requested() || execution_.health() != Health::Ready)
                    return;
                auto intent = strategy_.on_book(event.symbol, view);
                if (!intent || stop.stop_requested() || !trading)
                    return;
                create(*intent, event.time);
            } else if constexpr (std::is_same_v<T, BookReset>) {
                now = event.time;
                book_event = true;
                books_.erase(event.symbol);
                BookView invalid;
                execution_.book(event.symbol, invalid);
                transport_.observe(Market{event.symbol, {}, event.time}, invalid);
                if (!stop.stop_requested() && execution_.health() == Health::Ready) {
                    auto intent = strategy_.on_book(event.symbol, invalid);
                    if (intent && !stop.stop_requested() && trading)
                        create(*intent, event.time);
                }
            } else if constexpr (std::is_same_v<T, Timer>) {
                now = event.time;
                if (!stop.stop_requested() && execution_.health() == Health::Ready) {
                    auto intent = strategy_.on_timer(event.time);
                    if (intent && !stop.stop_requested() && trading)
                        create(*intent, event.time);
                }
            } else if constexpr (std::is_same_v<T, CreateRequest>) {
                create(event.intent, event.now);
            } else if constexpr (std::is_same_v<T, CancelRequest>) {
                auto d = execution_.cancel(event.id, event.now);
                if (!d.accepted) {
                    last_reject_ = d.reason;
                    return;
                }
                try {
                    transport_.cancel(event.id, execution_);
                } catch (...) {
                    execution_.uncertain(event.id);
                }
            } else if constexpr (std::is_same_v<T, AmendRequest>) {
                auto d = execution_.amend(event.id, event.price, event.lots, event.now);
                if (!d.accepted) {
                    last_reject_ = d.reason;
                    return;
                }
                auto replacement = *execution_.orders().at(event.id).amendment;
                try {
                    transport_.amend(replacement, execution_);
                } catch (...) {
                    execution_.uncertain(event.id);
                }
            } else if constexpr (std::is_same_v<T, AmendAck>) {
                execution_.amend_ack(event.id, event.sequence, event.accepted);
            } else if constexpr (std::is_same_v<T, CancelReject>) {
                execution_.cancel_rejected(event.id, event.sequence);
            } else if constexpr (std::is_same_v<T, Fill>)
                execution_.fill(event);
            else if constexpr (std::is_same_v<T, OrderReport>)
                execution_.update(event.id, event.state, event.cumulative);
            else if constexpr (std::is_same_v<T, Timeout>) {
                execution_.uncertain(event.id);
                books_.clear();
            } else if constexpr (std::is_same_v<T, Disconnect>)
                fault(event.reason);
            else if constexpr (std::is_same_v<T, std::unique_ptr<AccountSnapshot>>) {
                if (!event)
                    fault("missing_reconciliation");
                else if (!stop.stop_requested() && !execution_.reconcile(*event))
                    books_.clear();
            }
        },
        std::move(input));
    if (now && !stop.stop_requested() && execution_.health() == Health::Ready) {
        auto intents = strategy_.on_progress(*now, book_event, trading, StrategyAccount(execution_));
        for (const auto &intent : intents) {
            if (stop.stop_requested() || execution_.health() != Health::Ready)
                break;
            create(intent, *now);
        }
        if (!intents.empty() && execution_.health() == Health::Ready)
            strategy_.on_progress(*now, false, false, StrategyAccount(execution_));
    }
    if (execution_.counters().faults != faults) {
        books_.clear();
        strategy_.invalidate();
        transport_.reset();
    }
}
void Session::finish_strategy(Integer now) {
    strategy_.on_progress(now, false, false, StrategyAccount(execution_));
}
} // namespace arb
