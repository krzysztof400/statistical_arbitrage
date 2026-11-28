#pragma once
#include <gmpxx.h>
#include <cstdint>
#include <map>
#include <optional>
#include <string>
#include <vector>

namespace arb {
using Integer = std::int64_t;
using Money = mpq_class;
Money decimal(const std::string &text);
std::string display(const Money &value);
Integer units(const std::string &text, const Money &step, Integer minimum);
Integer timestamp_ns(Integer milliseconds);
struct Instrument {
    Money tick, lot;
    Money min_quantity{0}, min_notional{0};
    std::optional<Money> max_quantity{};
    Money scale() const { return tick * lot; }
};
using Instruments = std::map<std::string, Instrument>;
enum class Side { Buy, Sell };
struct Level {
    Integer price{}, lots{};
    bool operator==(const Level &) const = default;
};
struct BookUpdate {
    Integer id{}, sequence{};
    bool snapshot{};
    std::vector<Level> bids, asks;
};
struct BookView {
    Level bid{}, ask{};
    Integer time{};
    bool valid{};
};
class Book {
    std::map<Integer, Integer> bids_, asks_;
    Integer id_{}, sequence_{}, last_time_{};
    BookView view_{};

  public:
    void invalidate();
    BookView apply(const BookUpdate &update, Integer now);
    BookView view() const { return view_; }
};
struct Position {
    Integer lots{};
    Money basis{}, realized{}, fees{}, funding{};
    std::optional<Money> mark;
};
class Portfolio {
    Instruments instruments_;
    Money initial_, maker_, taker_;
    std::map<std::string, Position> positions_;

  public:
    Portfolio(Instruments instruments, Money initial, Money maker_bps, Money taker_bps);
    const Instruments &instruments() const { return instruments_; }
    const Position &position(const std::string &symbol) const { return positions_.at(symbol); }
    Money fill(const std::string &symbol, Side side, Integer price, Integer lots, bool maker);
    void mark(const std::string &symbol, const Money &price);
    void clear_mark(const std::string &symbol) { positions_.at(symbol).mark.reset(); }
    void funding(const std::string &symbol, const Money &mark, const Money &rate);
    std::optional<Money> average(const std::string &symbol) const;
    std::optional<Money> unrealized(const std::string &symbol) const;
    Money cash() const;
    std::optional<Money> equity() const;
    const Money &initial_cash() const { return initial_; }
    const Money &taker_bps() const { return taker_; }
    const Money &maker_bps() const { return maker_; }
};
} // namespace arb
