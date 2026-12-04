#include "stream_socket.hpp"
#include <array>
#include <cerrno>
#include <curl/curl.h>
#include <poll.h>
#include <stdexcept>
#include <string_view>
#include <thread>
#include <utility>

namespace arb::bybit {
namespace {
using namespace std::chrono_literals;
constexpr std::size_t message_limit = 1024 * 1024;

void check_curl(CURLcode code) {
    if (code != CURLE_OK)
        throw std::runtime_error("Bybit WebSocket transport: " + std::string(curl_easy_strerror(code)));
}

class CurlStreamSocket final : public StreamSocket {
    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> handle_{curl_easy_init(), curl_easy_cleanup};
    curl_socket_t socket_{CURL_SOCKET_BAD};
    std::string message_;

    bool wait(short events, Clock::time_point deadline) const {
        pollfd fd{socket_, events, 0};
        for (;;) {
            const auto time_left = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
            if (time_left <= 0ms)
                return false;
            const auto status = poll(&fd, 1, static_cast<int>(time_left.count()));
            if (status > 0) {
                if (fd.revents & events)
                    return true;
                throw std::runtime_error("Bybit WebSocket disconnected");
            }
            if (status < 0 && errno != EINTR)
                throw std::runtime_error("unable to poll Bybit WebSocket");
        }
    }

  public:
    explicit CurlStreamSocket(const char *endpoint) {
        if (!handle_)
            throw std::runtime_error("unable to create a Bybit WebSocket request");
        const auto set = [this](CURLoption option, auto value) {
            check_curl(curl_easy_setopt(handle_.get(), option, value));
        };
        set(CURLOPT_URL, endpoint);
        set(CURLOPT_PROTOCOLS_STR, "wss");
        set(CURLOPT_FOLLOWLOCATION, 0L);
        set(CURLOPT_CONNECTTIMEOUT_MS, 3000L);
        set(CURLOPT_TIMEOUT_MS, 5000L);
        set(CURLOPT_CONNECT_ONLY, 2L);
        check_curl(curl_easy_perform(handle_.get()));
        check_curl(curl_easy_getinfo(handle_.get(), CURLINFO_ACTIVESOCKET, &socket_));
        if (socket_ == CURL_SOCKET_BAD)
            throw std::runtime_error("unable to obtain Bybit WebSocket descriptor");
    }

    void send(const std::string &message) override {
        const auto deadline = Clock::now() + 3s;
        std::size_t offset = 0;
        while (Clock::now() < deadline) {
            std::size_t sent{};
            const auto code = curl_ws_send(handle_.get(), message.data() + offset,
                                          message.size() - offset, &sent, 0, CURLWS_TEXT);
            if (code != CURLE_AGAIN)
                check_curl(code);
            offset += sent;
            if (offset == message.size())
                return;
            if ((code == CURLE_AGAIN || sent == 0) && !wait(POLLOUT, deadline))
                break;
        }
        throw std::runtime_error("Bybit WebSocket send timed out");
    }

    std::optional<std::string> receive_until(Clock::time_point deadline) override {
        std::array<char, 8192> buffer;
        while (Clock::now() < deadline) {
            const curl_ws_frame *frame{};
            std::size_t count{};
            const auto code = curl_ws_recv(handle_.get(), buffer.data(), buffer.size(), &count, &frame);
            if (code == CURLE_AGAIN) {
                if (wait(POLLIN, deadline))
                    continue;
                return std::nullopt;
            }
            check_curl(code);
            if (frame->flags & CURLWS_CLOSE)
                throw std::runtime_error("Bybit WebSocket closed by peer");
            // libcurl replies to WebSocket protocol pings automatically.
            if (frame->flags & (CURLWS_PING | CURLWS_PONG))
                continue;
            if (!(frame->flags & CURLWS_TEXT) || (frame->flags & CURLWS_BINARY))
                throw std::runtime_error("expected a Bybit WebSocket text message");
            if (count > message_limit - message_.size() ||
                frame->bytesleft > static_cast<curl_off_t>(message_limit - message_.size() - count))
                throw std::runtime_error("Bybit WebSocket message exceeded size limit");
            message_.append(buffer.data(), count);
            if (frame->bytesleft == 0 && !(frame->flags & CURLWS_CONT))
                return std::exchange(message_, {});
        }
        return std::nullopt;
    }
};
} // namespace

StreamConnector testnet_connector(TestnetStream stream) {
    const auto *curl = curl_version_info(CURLVERSION_NOW);
    // Older versions cannot identify the type and end of received continuation frames.
    constexpr unsigned curl_8_15_0 = 0x080f00;
    if (curl->version_num < curl_8_15_0)
        throw std::runtime_error("the Bybit WebSocket probe requires libcurl 8.15.0 or later");
    const auto *protocol = curl->protocols;
    while (*protocol && std::string_view(*protocol) != "wss")
        ++protocol;
    if (!*protocol)
        throw std::runtime_error("the Bybit WebSocket probe requires libcurl with wss enabled");
    const auto *endpoint = stream == TestnetStream::Private
        ? "wss://stream-testnet.bybit.com/v5/private"
        : "wss://stream-testnet.bybit.com/v5/public/linear";
    return [endpoint](unsigned attempt) {
        if (attempt > 1)
            std::this_thread::sleep_for(std::chrono::seconds(attempt - 1));
        return std::make_unique<CurlStreamSocket>(endpoint);
    };
}

Json::Value parse_stream_message(const std::string &text) {
    Json::Value message;
    try {
        message = parse_json(text);
    } catch (const std::invalid_argument &) {
        throw std::runtime_error("invalid Bybit WebSocket JSON");
    }
    if (!message.isObject())
        throw std::runtime_error("invalid Bybit WebSocket message");
    return message;
}

bool matches_stream_request(const Json::Value &message, const char *request_id) {
    // Acknowledgments can omit req_id or return an empty string.
    return !message.isMember("req_id") || message["req_id"] == "" || message["req_id"] == request_id;
}
} // namespace arb::bybit
