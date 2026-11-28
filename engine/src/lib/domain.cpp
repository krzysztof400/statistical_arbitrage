#include "domain.hpp"
#include <algorithm>
#include <limits>
#include <set>
#include <stdexcept>

namespace arb {
Money decimal(const std::string &text) {
    bool negative = text.starts_with('-');
    std::string digits;
    std::size_t scale = 0;
    bool point = false;
    for (auto ch : text.substr(negative || text.starts_with('+'))) {
        if (ch == '.' && !point) {
            point = true;
            continue;
        }
        if (ch < '0' || ch > '9')
            throw std::invalid_argument("invalid decimal");
        digits += ch;
        scale += point;
    }
    if (digits.empty())
        throw std::invalid_argument("empty decimal");
    mpz_class denominator;
    mpz_ui_pow_ui(denominator.get_mpz_t(), 10, scale);
    Money result(mpz_class((negative ? "-" : "") + digits, 10), denominator);
    result.canonicalize();
    return result;
}

std::string display(const Money &value) {
    Money scaled = abs(value) * 100000000;
    mpz_class q = scaled.get_num() / scaled.get_den();
    mpz_class twice = (scaled.get_num() % scaled.get_den()) * 2;
    if (twice > scaled.get_den() || (twice == scaled.get_den() && mpz_odd_p(q.get_mpz_t())))
        ++q;
    std::string digits = q.get_str();
    if (digits.size() < 9)
        digits.insert(0, 9 - digits.size(), '0');
    digits.insert(digits.size() - 8, ".");
    return (value < 0 ? "-" : "") + digits;
}

Integer units(const std::string &text, const Money &step, Integer minimum) {
    if (step <= 0)
        throw std::invalid_argument("invalid step");
    Money value = decimal(text) / step;
    if (value.get_den() != 1)
        throw std::invalid_argument("off_grid");
    if (value < minimum || value > std::numeric_limits<Integer>::max())
        throw std::out_of_range("integer_range");
    return value.get_num().get_si();
}
Integer timestamp_ns(Integer ms) {
    if (ms < 0)
        throw std::invalid_argument("invalid_timestamp");
    if (ms > std::numeric_limits<Integer>::max() / 1000000)
        throw std::out_of_range("timestamp_overflow");
    return ms * 1000000;
}

void Book::invalidate() {
    bids_.clear();
    asks_.clear();
    view_ = {};
}
BookView Book::apply(const BookUpdate &u, Integer now) {
    bool late = now < last_time_;
    last_time_ = std::max(last_time_, now);
    if (late || u.id < 0 || u.sequence < 0 ||
        (!u.snapshot && u.id != 1 && (!view_.valid || u.id <= id_ || u.sequence <= sequence_))) {
        invalidate();
        return view_;
    }
    if (u.snapshot || u.id == 1)
        invalidate();
    auto apply_side = [](auto &side, const auto &levels) {
        std::set<Integer> seen;
        for (auto [p, q] : levels) {
            if (p <= 0 || q < 0 || !seen.insert(p).second)
                return false;
            if (q)
                side[p] = q;
            else
                side.erase(p);
        }
        return true;
    };
    if (!apply_side(bids_, u.bids) || !apply_side(asks_, u.asks) || bids_.empty() || asks_.empty() ||
        bids_.rbegin()->first >= asks_.begin()->first) {
        invalidate();
        return view_;
    }
    id_ = u.id;
    sequence_ = u.sequence;
    const auto [bp, bq] = *bids_.rbegin();
    const auto [ap, aq] = *asks_.begin();
    return view_ = {{bp, bq}, {ap, aq}, now, true};
}

Portfolio::Portfolio(Instruments instruments, Money initial, Money maker, Money taker)
    : instruments_(std::move(instruments)), initial_(initial), maker_(maker), taker_(taker) {
    if (initial < 0 || instruments_.empty())
        throw std::invalid_argument("invalid portfolio");
    for (const auto &[name, m] : instruments_) {
        if (name.empty() || m.lot <= 0 || m.tick <= 0 || m.min_quantity < 0 || m.min_notional < 0 ||
            (m.max_quantity && *m.max_quantity < m.min_quantity))
            throw std::invalid_argument("invalid instrument");
        positions_.emplace(name, Position{});
    }
}
Money Portfolio::fill(const std::string &s, Side side, Integer price, Integer lots, bool maker) {
    if (price <= 0 || lots <= 0)
        throw std::invalid_argument("invalid fill");
    auto &p = positions_.at(s);
    Integer next;
    if (__builtin_add_overflow(p.lots, side == Side::Buy ? lots : -lots, &next))
        throw std::overflow_error("position overflow");
    Money unit = instruments_.at(s).scale() * price;
    Money notional = unit * lots;
    if (p.lots == 0 || (p.lots > 0) == (side == Side::Buy)) {
        p.basis += notional;
    } else {
        mpz_class old = abs(mpz_class(p.lots));
        mpz_class closed = std::min(old, mpz_class(lots));
        Money released = p.basis * closed / old;
        p.realized += (p.lots > 0 ? 1 : -1) * (unit * closed - released);
        p.basis += unit * (lots - closed) - released;
    }
    p.lots = next;
    p.fees += notional * (maker ? maker_ : taker_) / 10000;
    return notional;
}
void Portfolio::mark(const std::string &s, const Money &m) {
    if (m <= 0)
        throw std::invalid_argument("invalid mark");
    positions_.at(s).mark = m;
}
void Portfolio::funding(const std::string &s, const Money &m, const Money &rate) {
    if (m <= 0)
        throw std::invalid_argument("invalid funding mark");
    auto &p = positions_.at(s);
    p.funding -= m * p.lots * instruments_.at(s).scale() * rate;
}
std::optional<Money> Portfolio::average(const std::string &s) const {
    const auto &p = position(s);
    if (!p.lots)
        return {};
    return p.basis / (abs(mpz_class(p.lots)) * instruments_.at(s).scale());
}
std::optional<Money> Portfolio::unrealized(const std::string &s) const {
    const auto &p = position(s);
    if (!p.lots)
        return Money(0);
    if (!p.mark)
        return {};
    return *p.mark * p.lots * instruments_.at(s).scale() - (p.lots > 0 ? p.basis : -p.basis);
}
Money Portfolio::cash() const {
    Money result = initial_;
    for (const auto &[s, p] : positions_)
        result += p.realized - p.fees + p.funding;
    return result;
}
std::optional<Money> Portfolio::equity() const {
    Money result = cash();
    for (const auto &[s, p] : positions_) {
        auto pnl = unrealized(s);
        if (!pnl)
            return {};
        result += *pnl;
    }
    return result;
}
} // namespace arb
