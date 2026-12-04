#include "execution.hpp"
#include "replay.hpp"
#include <algorithm>
#include <cerrno>
#include <cstring>
#include <fcntl.h>
#include <sys/file.h>
#include <unistd.h>

namespace arb {
namespace {
void check_io(bool ok, const char *action) {
    if (!ok)
        throw std::system_error(errno, std::generic_category(), action);
}
struct Fd {
    int fd;
    explicit Fd(int descriptor) : fd(descriptor) { check_io(fd >= 0, "open checkpoint"); }
    ~Fd() { ::close(fd); }
    Fd(const Fd &) = delete;
};
Json::Value encode(const Intent &i) {
    Json::Value v;
    v["id"] = i.id;
    v["symbol"] = i.symbol;
    v["buy"] = i.side == Side::Buy;
    v["price"] = Json::Int64(i.price);
    v["lots"] = Json::Int64(i.lots);
    v["reduce_only"] = i.reduce_only;
    return v;
}
Intent decode(const Json::Value &v) {
    if (!v["id"].isString() || !v["symbol"].isString() || !v["buy"].isBool() ||
        !v["reduce_only"].isBool() || !v["price"].isInt64() || !v["lots"].isInt64())
        throw std::invalid_argument("invalid checkpoint intent");
    return {v["id"].asString(),   v["symbol"].asString(), v["buy"].asBool() ? Side::Buy : Side::Sell,
            v["price"].asInt64(), v["lots"].asInt64(),    v["reduce_only"].asBool()};
}
Json::Value account_config(const Portfolio &p) {
    Json::Value v;
    v["initial"] = p.initial_cash().get_str();
    v["maker"] = p.maker_bps().get_str();
    v["taker"] = p.taker_bps().get_str();
    for (const auto &[s, m] : p.instruments()) {
        v["symbols"][s]["tick"] = m.tick.get_str();
        v["symbols"][s]["lot"] = m.lot.get_str();
    }
    return v;
}
bool active(State s) { return s == State::New || s == State::Partial; }
bool consistent(State s, Integer filled, Integer total) {
    if (filled < 0 || filled > total || total <= 0)
        return false;
    switch (s) {
    case State::Filled:
        return filled == total;
    case State::Partial:
        return filled > 0 && filled < total;
    case State::Rejected:
    case State::New:
        return filled == 0;
    case State::Cancelled:
    case State::Expired:
        return filled < total;
    default:
        return false;
    }
}
} // namespace

class Checkpoint {
    std::filesystem::path path_;
    Fd lock_;

  public:
    explicit Checkpoint(const std::filesystem::path &path)
        : path_(path),
          lock_(::open((path.string() + ".lock").c_str(), O_CLOEXEC | O_CREAT | O_RDWR, 0600)) {
        check_io(::flock(lock_.fd, LOCK_EX | LOCK_NB) == 0, "lock checkpoint");
    }
    std::optional<Json::Value> read() const {
        if (!std::filesystem::exists(path_))
            return {};
        return load_json(path_);
    }
    void write(const Json::Value &value) const {
        auto temp = path_.string() + ".tmp";
        Fd file(::open(temp.c_str(), O_CLOEXEC | O_CREAT | O_WRONLY | O_TRUNC | O_NOFOLLOW, 0600));
        auto bytes = compact(value) + "\n";
        for (std::size_t n = 0; n < bytes.size();) {
            auto count = ::write(file.fd, bytes.data() + n, bytes.size() - n);
            if (count < 0 && errno == EINTR)
                continue;
            check_io(count > 0, "write checkpoint");
            n += count;
        }
        check_io(::fsync(file.fd) == 0, "sync checkpoint");
        check_io(::rename(temp.c_str(), path_.c_str()) == 0, "publish checkpoint");
        auto parent = path_.has_parent_path() ? path_.parent_path() : std::filesystem::path(".");
        Fd dir(::open(parent.c_str(), O_DIRECTORY | O_RDONLY | O_CLOEXEC));
        check_io(::fsync(dir.fd) == 0, "sync checkpoint directory");
    }
};
bool terminal(State s) {
    return s == State::Filled || s == State::Rejected || s == State::Cancelled || s == State::Expired;
}
Execution::Execution(Portfolio p, Limits limits, const std::filesystem::path &path)
    : portfolio_(std::move(p)), limits_(std::move(limits)) {
    if (limits_.max_order <= 0 || limits_.max_position <= 0 || limits_.max_age_ns < 0 ||
        limits_.requests_per_second <= 0 || limits_.max_order_notional <= 0 || limits_.max_gross <= 0 ||
        limits_.max_loss <= 0 || limits_.leverage <= 0)
        throw std::invalid_argument("invalid risk limits");
    if (!path.empty()) {
        checkpoint_ = std::make_unique<Checkpoint>(path);
        restore();
    }
}
Execution::~Execution() = default;
void Execution::persist() {
    if (!checkpoint_)
        return;
    Json::Value v;
    v["schema_version"] = 1;
    v["config"] = account_config(portfolio_);
    v["killed"] = killed_;
    v["sequence"] = Json::UInt64(sequence_);
    v["now"] = Json::Int64(now_);
    v["requests"] = Json::arrayValue;
    for (auto time : requests_)
        v["requests"].append(Json::Int64(time));
    v["orders"] = Json::arrayValue;
    v["fills"] = Json::arrayValue;
    for (const auto &[id, o] : orders_) {
        Json::Value row = encode(o.intent);
        row["command"] = Json::UInt64(o.command_sequence);
        row["state"] = static_cast<int>(o.state);
        row["filled"] = Json::Int64(o.filled);
        row["cancel"] = o.cancel_pending;
        if (o.amendment)
            row["amend"] = encode(*o.amendment);
        v["orders"].append(row);
    }
    for (auto &f : history_) {
        Json::Value row;
        row["id"] = f.id;
        row["order"] = f.order_id;
        row["price"] = Json::Int64(f.price);
        row["lots"] = Json::Int64(f.lots);
        row["maker"] = f.maker;
        v["fills"].append(row);
    }
    try {
        checkpoint_->write(v);
    } catch (...) {
        storage_failed_ = true;
        disconnect("checkpoint_write_failed");
        throw;
    }
}
void Execution::restore() {
    auto saved = checkpoint_->read();
    if (!saved)
        return;
    const auto &v = *saved;
    if (v["schema_version"] != 1 || v["config"] != account_config(portfolio_) || !v["orders"].isArray() ||
        !v["fills"].isArray() || !v["killed"].isBool())
        throw std::runtime_error("incompatible checkpoint");
    if (!v["requests"].isArray() || !v["now"].isInt64() || v["now"].asInt64() < 0)
        throw std::runtime_error("invalid checkpoint clock");
    if (!v["sequence"].isUInt64())
        throw std::runtime_error("invalid checkpoint sequence");
    sequence_ = v["sequence"].asUInt64();
    now_ = v["now"].asInt64();
    for (auto &time : v["requests"]) {
        if (!time.isInt64() || time.asInt64() < 0 || time.asInt64() > now_ ||
            (!requests_.empty() && time.asInt64() < requests_.back()))
            throw std::runtime_error("invalid checkpoint rate window");
        requests_.push_back(time.asInt64());
    }
    killed_ = v["killed"].asBool();
    if (killed_)
        reason_ = "kill_switch";
    for (auto &row : v["orders"]) {
        Order o{decode(row), State::Unknown, 0, row["cancel"].asBool(), {}};
        if (!row["command"].isUInt64() || !row["cancel"].isBool())
            throw std::runtime_error("invalid checkpoint command");
        o.command_sequence = row["command"].asUInt64();
        if (!o.command_sequence || o.command_sequence > sequence_)
            throw std::runtime_error("invalid checkpoint command fence");
        int state = row["state"].asInt();
        if (!row["state"].isInt() || state < 0 || state > static_cast<int>(State::Unknown) ||
            o.intent.id.empty() || !portfolio_.instruments().contains(o.intent.symbol) ||
            o.intent.price <= 0 || o.intent.lots <= 0)
            throw std::runtime_error("invalid checkpoint order");
        o.state = static_cast<State>(state);
        if (row.isMember("amend")) {
            o.amendment = decode(row["amend"]);
            const auto &replacement = *o.amendment;
            if (replacement.id != o.intent.id || replacement.symbol != o.intent.symbol ||
                replacement.side != o.intent.side || replacement.reduce_only != o.intent.reduce_only ||
                replacement.price <= 0 || replacement.lots <= 0 || o.cancel_pending || terminal(o.state))
                throw std::runtime_error("invalid checkpoint amendment");
        }
        if (!orders_.emplace(o.intent.id, o).second)
            throw std::runtime_error("duplicate checkpoint order");
    }
    for (auto &row : v["fills"]) {
        if (!row["id"].isString() || !row["order"].isString() || !row["price"].isInt64() ||
            !row["lots"].isInt64() || !row["maker"].isBool())
            throw std::runtime_error("invalid checkpoint execution");
        Fill f{row["id"].asString(), row["order"].asString(), row["price"].asInt64(), row["lots"].asInt64(),
               row["maker"].asBool()};
        auto &o = orders_.at(f.order_id);
        if (f.id.empty() || !fills_.emplace(f.id, f).second || f.lots <= 0 ||
            std::max(o.intent.lots, o.amendment ? o.amendment->lots : o.intent.lots) - o.filled < f.lots)
            throw std::runtime_error("invalid checkpoint fill");
        portfolio_.fill(o.intent.symbol, o.intent.side, f.price, f.lots, f.maker);
        o.filled += f.lots;
        history_.push_back(f);
    }
    for (auto &row : v["orders"]) {
        const auto &o = orders_.at(row["id"].asString());
        if (!row["filled"].isInt64() || row["filled"].asInt64() != o.filled)
            throw std::runtime_error("checkpoint fill mismatch");
        if ((terminal(o.state) || active(o.state)) && !consistent(o.state, o.filled, o.intent.lots))
            throw std::runtime_error("inconsistent checkpoint state");
    }
}
Decision Execution::reject(std::string reason) {
    ++counters_.rejected;
    return {false, std::move(reason)};
}
void Execution::disconnect(std::string reason) {
    market_.clear();
    for (const auto &[s, meta] : portfolio_.instruments())
        portfolio_.clear_mark(s);
    ++counters_.faults;
    if (health_ != Health::Stopped && health_ != Health::Stopping)
        health_ = Health::Degraded;
    last_fault_ = reason;
    reason_ = std::move(reason);
}
void Execution::book(const std::string &symbol, BookView v) {
    if (!portfolio_.instruments().contains(symbol)) {
        disconnect("unknown_symbol");
        return;
    }
    if (!v.valid || v.bid.price <= 0 || v.ask.price <= v.bid.price || v.bid.lots <= 0 || v.ask.lots <= 0 ||
        v.time < 0 || (market_.contains(symbol) && v.time < market_.at(symbol).time)) {
        market_.erase(symbol);
        portfolio_.clear_mark(symbol);
        return;
    }
    market_[symbol] = v;
    portfolio_.mark(symbol, (Money(v.ask.price) + v.bid.price) / 2);
}
bool Execution::fresh(Integer now) const {
    for (auto &[s, m] : portfolio_.instruments()) {
        auto it = market_.find(s);
        if (it == market_.end() || now < it->second.time || now - it->second.time > limits_.max_age_ns)
            return false;
    }
    return true;
}
Decision Execution::risk(const Intent &i, Integer now, bool amend) {
    if (health_ != Health::Ready || killed_)
        return reject(reason_);
    if (now < now_)
        return reject("clock_regression");
    now_ = now;
    if (!fresh(now))
        return reject("invalid_or_stale_book");
    if (i.id.empty() || !portfolio_.instruments().contains(i.symbol) || i.lots <= 0 || i.price <= 0 ||
        i.lots > limits_.max_order)
        return reject("invalid_order");
    const auto &m = portfolio_.instruments().at(i.symbol);
    Money quantity = m.lot * i.lots, notional = quantity * m.tick * i.price;
    if (quantity < m.min_quantity || (m.max_quantity && quantity > *m.max_quantity) ||
        notional < m.min_notional || notional > limits_.max_order_notional)
        return reject("instrument_or_order_limit");
    auto equity = portfolio_.equity();
    if (!equity || portfolio_.initial_cash() - *equity >= limits_.max_loss)
        return reject("loss_limit");
    Money gross = 0, pending_fees = 0;
    Money fee_rate = std::max({Money(0), portfolio_.maker_bps(), portfolio_.taker_bps()}) / 10000;
    for (const auto &[symbol, meta] : portfolio_.instruments()) {
        auto pos = portfolio_.position(symbol).lots;
        Money buys = 0, sells = 0, reduce_buys = 0, reduce_sells = 0;
        Money mark = market_.at(symbol).ask.price;
        Money reserved = 0;
        auto reserve = [&](const Intent &intent, Integer filled, const std::optional<Intent> &alternate) {
            Integer lots = std::max(intent.lots, alternate ? alternate->lots : intent.lots) - filled;
            Money px =
                std::max(mark, Money(std::max(intent.price, alternate ? alternate->price : intent.price)));
            (intent.side == Side::Buy ? buys : sells) += lots;
            if (intent.reduce_only)
                (intent.side == Side::Buy ? reduce_buys : reduce_sells) += lots;
            Money notional = px * lots * meta.scale();
            if (!intent.reduce_only)
                reserved += notional;
            pending_fees += notional * fee_rate;
        };
        for (const auto &[id, o] : orders_) {
            if (o.intent.symbol != symbol || terminal(o.state))
                continue;
            reserve(o.intent, o.filled, amend && id == i.id ? std::optional<Intent>(i) : o.amendment);
        }
        if (!amend && i.symbol == symbol)
            reserve(i, 0, {});
        if ((reduce_buys > 0 && buys > -Money(pos)) || (reduce_sells > 0 && sells > Money(pos)))
            return reject("reduce_only");
        if (Money(pos) + buys > limits_.max_position || Money(pos) - sells < -limits_.max_position)
            return reject("position_limit");
        gross += abs(Money(pos)) * mark * meta.scale() + reserved;
    }
    if (gross > limits_.max_gross || gross / limits_.leverage + pending_fees > *equity)
        return reject("gross_or_margin_limit");
    return rate(now);
}
Decision Execution::rate(Integer now) {
    std::erase_if(requests_, [&](Integer t) { return now - t >= 1000000000; });
    if (requests_.size() >= static_cast<std::size_t>(limits_.requests_per_second))
        return reject("rate_limit");
    if (sequence_ == UINT64_MAX)
        return reject("command_sequence_exhausted");
    ++sequence_;
    requests_.push_back(now);
    return {true, {}};
}
Decision Execution::submit(const Intent &i, Integer now) {
    if (orders_.contains(i.id))
        return reject("duplicate_order_id");
    auto d = risk(i, now, false);
    if (d.accepted) {
        orders_.emplace(i.id, Order{i, State::PendingSubmit, 0, false, {}, sequence_});
        persist();
        ++counters_.accepted;
    }
    return d;
}
Decision Execution::amend(const std::string &id, Integer price, Integer lots, Integer now) {
    auto it = orders_.find(id);
    if (it == orders_.end() || !active(it->second.state) || it->second.amendment ||
        it->second.cancel_pending || lots <= it->second.filled)
        return reject("invalid_amend");
    auto intent = it->second.intent;
    intent.price = price;
    intent.lots = lots;
    auto d = risk(intent, now, true);
    if (d.accepted) {
        it->second.command_sequence = sequence_;
        it->second.amendment = intent;
        persist();
    }
    return d;
}
Decision Execution::cancel(const std::string &id, Integer now) {
    auto it = orders_.find(id);
    if (health_ != Health::Ready || now < now_ || it == orders_.end() || !active(it->second.state) ||
        it->second.cancel_pending || it->second.amendment)
        return reject("invalid_cancel");
    now_ = now;
    auto budget = rate(now);
    if (!budget.accepted)
        return budget;
    it->second.command_sequence = sequence_;
    it->second.cancel_pending = true;
    persist();
    return {true, {}};
}
void Execution::cancel_rejected(const std::string &id, std::uint64_t sequence) {
    auto it = orders_.find(id);
    if (it == orders_.end()) {
        disconnect("unknown_cancel_response");
        return;
    }
    if (sequence > it->second.command_sequence) {
        disconnect("unknown_cancel_response");
        return;
    }
    if (sequence != it->second.command_sequence || !it->second.cancel_pending)
        return;
    it->second.cancel_pending = false;
    persist();
}
void Execution::amend_ack(const std::string &id, std::uint64_t sequence, bool accepted) {
    auto it = orders_.find(id);
    if (it == orders_.end()) {
        disconnect("unknown_amend_response");
        return;
    }
    auto &o = it->second;
    if (sequence > o.command_sequence) {
        disconnect("unknown_amend_response");
        return;
    }
    if (terminal(o.state) || sequence != o.command_sequence || !o.amendment)
        return;
    if (o.state == State::Unknown) {
        uncertain(id);
        return;
    }
    if (accepted) {
        if (o.amendment->lots <= o.filled) {
            uncertain(id);
            return;
        }
        o.intent = *o.amendment;
    }
    o.amendment.reset();
    persist();
}
void Execution::update(const std::string &id, State state, Integer cumulative) {
    auto it = orders_.find(id);
    if (it == orders_.end()) {
        disconnect("unknown_order");
        return;
    }
    auto &o = it->second;
    // A late create acknowledgement cannot undo an execution.
    if (state == State::New && cumulative == 0 && (o.filled > 0 || terminal(o.state)))
        return;
    if (state == o.state && cumulative == o.filled)
        return;
    if (o.amendment && state == State::Filled && o.amendment->lots != o.intent.lots) {
        disconnect("amend_fill_race");
        return;
    }
    if (terminal(o.state) || state == State::Unknown || !consistent(state, cumulative, o.intent.lots) ||
        cumulative != o.filled || (state == State::Rejected && active(o.state))) {
        disconnect("order_update_mismatch");
        return;
    }
    o.state = state;
    if (terminal(state)) {
        o.amendment.reset();
        o.cancel_pending = false;
    }
    persist();
}
void Execution::fill(const Fill &f) {
    auto existing = fills_.find(f.id);
    if (existing != fills_.end()) {
        if (existing->second == f)
            ++counters_.duplicates;
        else
            disconnect("conflicting_execution");
        return;
    }
    auto it = orders_.find(f.order_id);
    if (it == orders_.end() || f.id.empty() || f.price <= 0 || f.lots <= 0) {
        disconnect("invalid_execution");
        return;
    }
    auto &o = it->second;
    auto permits = [&](const Intent &intent) {
        return f.lots <= intent.lots - o.filled &&
               (intent.side == Side::Buy ? f.price <= intent.price : f.price >= intent.price);
    };
    bool original = permits(o.intent);
    bool amended = o.amendment && permits(*o.amendment);
    if (terminal(o.state) || (!original && !amended)) {
        disconnect("execution_mismatch");
        return;
    }
    portfolio_.fill(o.intent.symbol, o.intent.side, f.price, f.lots, f.maker);
    o.filled += f.lots;
    o.state = o.filled == o.intent.lots ? State::Filled : State::Partial;
    if (o.amendment && (!original || o.filled >= std::min(o.intent.lots, o.amendment->lots))) {
        o.state = State::Unknown;
        disconnect("amend_fill_race");
    }
    if (terminal(o.state)) {
        o.cancel_pending = false;
        o.amendment.reset();
    }
    fills_.emplace(f.id, f);
    history_.push_back(f);
    ++counters_.fills;
    persist();
}
void Execution::uncertain(const std::string &id) {
    auto it = orders_.find(id);
    if (it != orders_.end() && !terminal(it->second.state))
        it->second.state = State::Unknown;
    disconnect("uncertain_command");
    persist();
}
bool Execution::reconcile(const AccountSnapshot &remote) {
    if (health_ == Health::Stopping || health_ == Health::Stopped || storage_failed_ || killed_)
        return false;
    auto fail = [&] {
        disconnect("reconciliation_mismatch");
        return false;
    };
    if (remote.command_fence != sequence_ || remote.cash != portfolio_.cash() ||
        remote.positions.size() != portfolio_.instruments().size() ||
        remote.orders.size() != orders_.size())
        return fail();
    for (auto &[s, m] : portfolio_.instruments())
        if (!remote.positions.contains(s) || remote.positions.at(s).lots != portfolio_.position(s).lots ||
            remote.positions.at(s).basis != portfolio_.position(s).basis)
            return fail();
    for (auto &[id, o] : orders_) {
        auto it = remote.orders.find(id);
        if (it == remote.orders.end())
            return fail();
        auto &r = it->second;
        if ((r.intent != o.intent && (!o.amendment || r.intent != *o.amendment)) || r.filled != o.filled ||
            !consistent(r.state, r.filled, r.intent.lots) || (terminal(o.state) && o.state != r.state))
            return fail();
    }
    for (auto &[id, r] : remote.orders) {
        auto &o = orders_.at(id);
        o.intent = r.intent;
        o.state = r.state;
        o.cancel_pending = false;
        o.amendment.reset();
    }
    if (health_ != Health::Ready)
        market_.clear();
    persist();
    health_ = Health::Ready;
    reason_ = "ready";
    return true;
}
void Execution::kill() {
    killed_ = true;
    disconnect("kill_switch");
    persist();
}
void Execution::stop() {
    health_ = Health::Stopping;
    reason_ = "stopping";
    persist();
    health_ = Health::Stopped;
    bool open = std::any_of(orders_.begin(), orders_.end(),
                            [](const auto &entry) { return !terminal(entry.second.state); });
    reason_ = open ? "stopped_with_outstanding_orders" : "stopped";
}
} // namespace arb
