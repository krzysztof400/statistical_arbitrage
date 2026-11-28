#include "build_info.hpp"
#include "affinity.hpp"
#include "queue.hpp"
#include "replay.hpp"
#include <algorithm>
#include <barrier>
#include <charconv>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sched.h>
#include <sys/utsname.h>

using namespace arb;
using Clock = std::chrono::steady_clock;
namespace {

struct alignas(8) Message {
    std::array<std::uint64_t, ARB_MESSAGE_BYTES / sizeof(std::uint64_t)> words{};
};
static_assert(sizeof(Message) == ARB_MESSAGE_BYTES);
std::uint64_t ns() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now().time_since_epoch()).count();
}
std::uint64_t count(const std::string &s) {
    std::uint64_t n{};
    auto [end, error] = std::from_chars(s.data(), s.data() + s.size(), n);
    if (error != std::errc{} || end != s.data() + s.size())
        throw std::invalid_argument("invalid integer: " + s);
    return n;
}

} // namespace
int main(int argc, char **argv) try {
    std::uint64_t messages = 100000, warmup = 10000;
    int producer_cpu = -1, consumer_cpu = -1;
    std::filesystem::path output;
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--build-info") {
            std::cout << compact(build_info()) << '\n';
            return 0;
        }
        if (++i == argc)
            throw std::invalid_argument("missing value for " + arg);
        if (arg == "--messages")
            messages = count(argv[i]);
        else if (arg == "--warmup")
            warmup = count(argv[i]);
        else if (arg == "--output")
            output = argv[i];
        else if (arg == "--producer-cpu" || arg == "--consumer-cpu") {
            auto cpu = count(argv[i]);
            if (cpu >= CPU_SETSIZE)
                throw std::invalid_argument("invalid CPU index");
            (arg == "--producer-cpu" ? producer_cpu : consumer_cpu) = static_cast<int>(cpu);
        } else
            throw std::invalid_argument("unknown option: " + arg);
    }
    if (output.empty() || !messages || messages > 100000000 || warmup > 100000000)
        throw std::invalid_argument("supply --output DIR and 1..100000000 measured messages");
    if (build_info()["profile"] != "benchmark")
        throw std::invalid_argument("timing requires the benchmark profile");
    auto queue = std::make_unique<Queue<Message, ARB_QUEUE_CAPACITY>>();
    std::vector<std::uint64_t> latency(messages);
    auto manifest = build_info();
    for (int cpu : allowed_cpus())
        manifest["allowed_cpus"].append(cpu);
    struct utsname machine;
    if (uname(&machine))
        throw std::runtime_error("cannot read machine information");
    manifest["kernel"] = machine.release;
    manifest["architecture"] = machine.machine;
    manifest["hostname"] = machine.nodename;
    std::ifstream cpuinfo("/proc/cpuinfo");
    for (std::string line; std::getline(cpuinfo, line);) {
        if (line.starts_with("model name")) {
            manifest["cpu"] = line.substr(line.find(':') + 2);
            break;
        }
    }
    manifest["producer_cpu"] = producer_cpu;
    manifest["consumer_cpu"] = consumer_cpu;
    manifest["clock"] = "steady_clock";
    manifest["workload"] = "synthetic_closed_loop";
    std::uint64_t clock_overhead = UINT64_MAX;
    for (int i = 0; i < 1000; ++i) {
        auto a = ns();
        auto b = ns();
        clock_overhead = std::min(clock_overhead, b - a);
    }
    manifest["min_clock_pair_ns"] = Json::UInt64(clock_overhead);
    std::uint64_t full = 0, empty = 0, end = 0, begin = 0;
    int actual_consumer = -1;
    auto allowed = manifest["allowed_cpus"];
    for (auto cpu : {producer_cpu, consumer_cpu}) {
        if (cpu >= 0 && std::find(allowed.begin(), allowed.end(), Json::Value(cpu)) == allowed.end())
            throw std::invalid_argument("requested CPU outside allowed affinity");
    }
    std::barrier phase(2);
    bool ordered = true;
    std::exception_ptr consumer_error;
    std::thread consumer([&] {
        try {
            pin_thread(consumer_cpu);
            actual_consumer = sched_getcpu();
        } catch (...) {
            consumer_error = std::current_exception();
        }
        phase.arrive_and_wait();
        auto consume = [&](std::uint64_t total, bool measured) {
            for (std::uint64_t i = 0; i < total; ++i) {
                Message m;
                while (!queue->try_pop(m)) {
                    if (measured)
                        ++empty;
                    wait_hint();
                }
                if (measured)
                    latency[i] = ns() - m.words[1];
                ordered = ordered && m.words[0] == i &&
                          m.words.back() == (ARB_MESSAGE_BYTES == 16 ? m.words[1] : i);
            }
        };
        consume(warmup, false);
        phase.arrive_and_wait();
        consume(messages, true);
        end = ns();
    });
    std::exception_ptr producer_error;
    try {
        pin_thread(producer_cpu);
    } catch (...) {
        producer_error = std::current_exception();
    }
    int actual_producer = sched_getcpu();
    phase.arrive_and_wait();
    auto produce = [&](std::uint64_t total, bool measured) {
        for (std::uint64_t i = 0; i < total; ++i) {
            Message m;
            m.words.fill(i);
            do {
                m.words[1] = ns();
                if (queue->try_push(std::move(m)))
                    break;
                if (measured)
                    ++full;
                wait_hint();
            } while (true);
        }
    };
    produce(warmup, false);
    phase.arrive_and_wait();
    begin = ns();
    produce(messages, true);
    queue->close();
    consumer.join();
    if (consumer_error)
        std::rethrow_exception(consumer_error);
    if (producer_error)
        std::rethrow_exception(producer_error);
    if (!ordered || end <= begin)
        throw std::runtime_error("invalid measurement");
    // Each invocation owns a new directory, including repeated CTest runs.
    std::filesystem::create_directories(output);
    auto run = output / (manifest["build_id"].asString().substr(0, 12) + "-" + std::to_string(begin));
    if (!std::filesystem::create_directory(run))
        throw std::runtime_error("measurement directory exists");
    std::ofstream raw(run / "latency_ns.csv");
    raw.exceptions(std::ios::failbit | std::ios::badbit);
    raw << "sequence,latency_ns\n";
    for (std::size_t i = 0; i < latency.size(); ++i)
        raw << i << ',' << latency[i] << '\n';
    raw.close();
    std::sort(latency.begin(), latency.end());
    auto quantile = [&](unsigned permille) {
        return Json::UInt64(latency[(messages * permille + 999) / 1000 - 1]);
    };
    manifest["producer_start_cpu"] = actual_producer;
    manifest["consumer_start_cpu"] = actual_consumer;
    manifest["messages"] = Json::UInt64(messages);
    manifest["warmup"] = Json::UInt64(warmup);
    manifest["full_attempts"] = Json::UInt64(full);
    manifest["empty_attempts"] = Json::UInt64(empty);
    manifest["elapsed_ns"] = Json::UInt64(end - begin);
    manifest["dequeued"] = Json::UInt64(messages);
    manifest["enqueued"] = Json::UInt64(messages);
    manifest["messages_per_second"] = messages * 1e9 / static_cast<double>(end - begin);
    manifest["p50_ns"] = quantile(500);
    manifest["p99_ns"] = quantile(990);
    manifest["p999_ns"] = quantile(999);
    manifest["max_ns"] = Json::UInt64(latency.back());
    // Power-of-two upper limits in nanoseconds, plus an exact zero bucket.
    std::map<std::uint64_t, std::uint64_t> histogram;
    for (auto sample : latency)
        ++histogram[sample ? std::bit_ceil(sample) : 0];
    for (auto [upper, frequency] : histogram) {
        Json::Value bin;
        bin["upper_ns"] = Json::UInt64(upper);
        bin["count"] = Json::UInt64(frequency);
        manifest["histogram"].append(bin);
    }
    std::ofstream summary(run / "manifest.json");
    summary.exceptions(std::ios::failbit | std::ios::badbit);
    summary << manifest << '\n';
    summary.close();
    std::cout << run.string() << '\n';
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
