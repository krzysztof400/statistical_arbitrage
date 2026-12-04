#pragma once
#include "paper.hpp"
#include <json/json.h>
#include <iosfwd>

namespace arb {
void run_replay(Execution &execution, Strategy &strategy, std::istream &input, std::ostream &output);
}
