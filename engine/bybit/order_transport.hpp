#pragma once
#include "http.hpp"
#include "paper.hpp"
#include "replay.hpp"
#include <functional>

namespace arb::bybit {
class OrderTransport final : public Transport {
  public:
    using Post = std::function<HttpReply(const std::string &path, const std::vector<std::string> &headers,
                                         const std::string &body)>;
    OrderTransport(std::string key, std::string secret);
    OrderTransport(std::string key, std::string secret, Post post, std::function<Integer()> utc_ms);
    void send(const Intent &intent, BookView, Execution &owner) override;
    void amend(const Intent &replacement, Execution &owner) override;
    void cancel(const std::string &id, Execution &owner) override;
    void cancel_all(const std::string &symbol, Execution &owner);

  private:
    enum class Command { Create, Amend, Cancel };
    std::string key_, secret_;
    Post post_;
    std::function<Integer()> utc_ms_;
    Json::Value post(const char *path, const Json::Value &body);
    void dispatch(Command command, const Intent &intent, Execution &owner);
};
} // namespace arb::bybit
