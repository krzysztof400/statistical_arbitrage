#include "affinity.hpp"
#include <cerrno>
#include <sched.h>
#include <stdexcept>
#include <system_error>

namespace arb {
std::vector<int> allowed_cpus() {
    cpu_set_t mask;
    if (sched_getaffinity(0, sizeof(mask), &mask))
        throw std::system_error(errno, std::generic_category(), "read CPU affinity");
    std::vector<int> result;
    for (int cpu = 0; cpu < CPU_SETSIZE; ++cpu)
        if (CPU_ISSET(cpu, &mask))
            result.push_back(cpu);
    return result;
}
void pin_thread(int cpu) {
    if (cpu == -1)
        return;
    if (cpu < 0 || cpu >= CPU_SETSIZE)
        throw std::invalid_argument("invalid CPU index");
    cpu_set_t mask;
    CPU_ZERO(&mask);
    CPU_SET(cpu, &mask);
    if (sched_setaffinity(0, sizeof(mask), &mask))
        throw std::system_error(errno, std::generic_category(), "set CPU affinity");
}
} // namespace arb
