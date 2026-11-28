#pragma once
#include "domain.hpp"
#include <filesystem>
#include <memory>

namespace arb {
enum class Health { Starting, Ready, Degraded, Stopping, Stopped };
enum class State { PendingSubmit, New, Partial, Filled, Cancelled, Rejected, Expired, Unknown };
bool terminal(State state);
struct Intent {
    std::string id, symbol;
    Side side{};
    Integer price{}, lots{};
    bool reduce_only{};
    bool operator==(const Intent &) const = default;
};
struct Order {
    Intent intent;
    State state{State::PendingSubmit};
    Integer filled{};
    bool cancel_pending{};
    std::optional<Intent> amendment;
    std::uint64_t command_sequence{};
};
struct Fill {
    std::string id, order_id;
    Integer price{}, lots{};
    bool maker{};
    bool operator==(const Fill &) const = default;
};
struct Limits {
    Integer max_order{}, max_position{}, max_age_ns{}, requests_per_second{};
    Money max_order_notional{}, max_gross{}, max_loss{}, leverage{1};
};
struct RemoteOrder {
    Intent intent;
    State state;
    Integer filled;
};
struct RemotePosition {
    Integer lots{};
    Money basis{};
};
struct AccountSnapshot {
    Money cash;
    std::map<std::string, RemotePosition> positions;
    // Complete fenced history for this account, including terminal and uncertain local IDs.
    std::map<std::string, RemoteOrder> orders;
    std::uint64_t command_fence{};
};
struct Decision {
    bool accepted;
    std::string reason;
};
struct Counters {
    std::uint64_t accepted{}, rejected{}, fills{}, duplicates{}, faults{};
};
class Checkpoint;
class Execution {
    Portfolio portfolio_;
    Limits limits_;
    std::map<std::string, BookView> market_;
    std::map<std::string, Order> orders_;
    std::map<std::string, Fill> fills_;
    std::vector<Fill> history_;
    std::vector<Integer> requests_;
    std::unique_ptr<Checkpoint> checkpoint_;
    Integer now_{};
    std::uint64_t sequence_{};
    Health health_{Health::Starting};
    std::string last_fault_;
    std::string reason_{"startup_reconciliation"};
    Counters counters_;
    bool killed_{}, storage_failed_{};
    Decision reject(std::string reason);
    Decision rate(Integer now);
    bool fresh(Integer now) const;
    Decision risk(const Intent &intent, Integer now, bool amend);
    void persist();
    void restore();

  public:
    Execution(Portfolio portfolio, Limits limits, const std::filesystem::path &checkpoint = {});
    ~Execution();
    Execution(const Execution &) = delete;
    Execution &operator=(const Execution &) = delete;
    Decision submit(const Intent &intent, Integer now);
    Decision cancel(const std::string &id, Integer now);
    Decision amend(const std::string &id, Integer price, Integer total_lots, Integer now);
    void amend_ack(const std::string &id, std::uint64_t sequence, bool accepted);
    void cancel_rejected(const std::string &id, std::uint64_t sequence);
    void update(const std::string &id, State state, Integer cumulative);
    void fill(const Fill &fill);
    void uncertain(const std::string &id);
    void disconnect(std::string reason);
    bool reconcile(const AccountSnapshot &remote);
    void book(const std::string &symbol, BookView view);
    void kill();
    void stop();
    const Portfolio &portfolio() const { return portfolio_; }
    const auto &orders() const { return orders_; }
    std::uint64_t command_sequence() const { return sequence_; }
    Health health() const { return health_; }
    const auto &last_fault() const { return last_fault_; }
    const auto &reason() const { return reason_; }
    const auto &counters() const { return counters_; }
};
} // namespace arb
