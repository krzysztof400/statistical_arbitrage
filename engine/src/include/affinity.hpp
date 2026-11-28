#pragma once
#include <vector>

namespace arb {
std::vector<int> allowed_cpus();
void pin_thread(int cpu);
} // namespace arb
