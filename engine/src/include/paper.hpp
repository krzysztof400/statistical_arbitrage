#pragma once
#include "queue.hpp"
#include "affinity.hpp"
#include "strategy.hpp"
#include <stop_token>
#include <variant>

namespace arb {
struct Market {
    std::string symbol;
    BookUpdate update;
    Integer time{};
    std::optional<Integer> exchange_time{};
};
struct BookReset {
    std::string symbol;
    Integer time;
};
struct Timer {
    Integer time;
};
struct OrderReport {
    std::string id;
    State state;
    Integer cumulative;
};
struct Timeout {
    std::string id;
};
struct Disconnect {
    std::string reason;
};
struct CreateRequest {
    Intent intent;
    Integer now;
};
struct CancelRequest {
    std::string id;
    Integer now;
};
struct AmendRequest {
    std::string id;
    Integer price, lots, now;
};
struct AmendAck {
    std::string id;
    std::uint64_t sequence;
    bool accepted;
};
struct CancelReject {
    std::string id;
    std::uint64_t sequence;
};
using Input = std::variant<Market, Fill, OrderReport, Timeout, Disconnect, std::unique_ptr<AccountSnapshot>,
                           CreateRequest, CancelRequest, AmendRequest, AmendAck, CancelReject, BookReset, Timer>;

class Transport {
  public:
    virtual ~Transport() = default;
    // The intent and its reservation have been recorded before this call. Throwing means uncertain.
    virtual void observe(const Market &, BookView) {}
    virtual void reset() {}
    virtual void cancel(const std::string &id, Execution &feedback) = 0;
    virtual void amend(const Intent &replacement, Execution &feedback) = 0;
    virtual void send(const Intent &intent, BookView view, Execution &feedback) = 0;
};
class PaperTransport final : public Transport {
    // Track consumption at each displayed level until an update replaces that level.
    std::map<std::tuple<std::string, Side, Integer>, Integer> consumed_;

  public:
    void observe(const Market &event, BookView view) override;
    void reset() override { consumed_.clear(); }
    void cancel(const std::string &id, Execution &feedback) override;
    void amend(const Intent &replacement, Execution &feedback) override;
    void send(const Intent &intent, BookView view, Execution &feedback) override;
};
class Session {
    Execution &execution_;
    Strategy &strategy_;
    Transport &transport_;
    std::map<std::string, Book> books_;
    std::string last_reject_;
    std::vector<std::pair<std::string, std::string>> create_rejections_;
    std::uint64_t suppressed_{};
    void create(const Intent &intent, Integer now);

  public:
    Session(Execution &execution, Strategy &strategy, Transport &transport)
        : execution_(execution), strategy_(strategy), transport_(transport) {}
    void handle(Input event, std::stop_token stop = {}, std::optional<Integer> feedback_time = {},
                bool trading = true);
    void finish_strategy(Integer now);
    void fault(const std::string &reason);
    std::uint64_t suppressed_commands() const { return suppressed_; }
    const std::string &last_reject() const { return last_reject_; }
    const auto &create_rejections() const { return create_rejections_; }
    void stop() { execution_.stop(); }
};

// Single ingress producer; the worker exclusively owns Session until finish/shutdown joins it.
template <std::size_t Capacity = ARB_QUEUE_CAPACITY> class Runtime {
    Session &session_;
    int cpu_;
    Queue<Input, Capacity> queue_;
    std::atomic<bool> overflow_{};
    std::stop_source stop_;
    std::exception_ptr error_;
    std::thread worker_;
    void work() noexcept {
        try {
            pin_thread(cpu_);
            bool faulted = false;
            Input event;
            while (receive(queue_, event)) {
                if (overflow_.load(std::memory_order_acquire) && !faulted) {
                    session_.fault("ingress_overflow");
                    faulted = true;
                }
                session_.handle(std::move(event), stop_.get_token());
            }
            if (overflow_.load(std::memory_order_acquire) && !faulted)
                session_.fault("ingress_overflow");
            session_.stop();
        } catch (...) {
            error_ = std::current_exception();
            session_.fault("runtime_failure");
            stop_.request_stop();
        }
    }

  public:
    explicit Runtime(Session &session, int cpu = -1)
        : session_(session), cpu_(cpu), worker_([this] { work(); }) {}
    ~Runtime() {
        stop_.request_stop();
        queue_.close();
        if (worker_.joinable())
            worker_.join();
    }
    bool post(Input &&event) {
        if (stop_.stop_requested() || overflowed() || queue_.closed())
            return false;
        if (queue_.try_push(std::move(event)))
            return true;
        stop_.request_stop();
        overflow_.store(true, std::memory_order_release);
        return false;
    }
    bool overflowed() const { return overflow_.load(std::memory_order_acquire); }
    // End of input drains previously admitted work. Operator shutdown suppresses further decisions.
    void finish() {
        queue_.close();
        if (worker_.joinable())
            worker_.join();
        if (error_)
            std::rethrow_exception(error_);
    }
    void request_stop() { stop_.request_stop(); }
    void shutdown() {
        request_stop();
        finish();
    }
};
} // namespace arb
