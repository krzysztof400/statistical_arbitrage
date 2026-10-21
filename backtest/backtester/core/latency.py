from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class LatencySpec:
    distribution: str = "constant"
    value_ns: int = 0
    low_ns: int = 0
    high_ns: int = 0
    mu: float = 0.0
    sigma: float = 1.0
    empirical_path: Path | None = None


class LatencySampler:
    def __init__(self, spec: LatencySpec, seed: int = 0) -> None:
        self.spec = spec
        self._random = random.Random(seed)
        self._samples = self._load_samples(spec.empirical_path)
        if spec.distribution not in {"constant", "uniform", "lognormal", "empirical"}:
            raise ValueError(f"unsupported latency distribution: {spec.distribution}")

    @staticmethod
    def _load_samples(path: Path | None) -> tuple[int, ...]:
        if path is None:
            return ()
        values = tuple(int(line.strip()) for line in path.read_text().splitlines() if line.strip())
        if not values:
            raise ValueError(f"empirical latency file is empty: {path}")
        if any(value < 0 for value in values):
            raise ValueError("latency samples must be non-negative")
        return values

    def sample(self) -> int:
        spec = self.spec
        if spec.distribution == "constant":
            value = spec.value_ns
        elif spec.distribution == "uniform":
            value = self._random.randint(spec.low_ns, spec.high_ns)
        elif spec.distribution == "lognormal":
            value = round(self._random.lognormvariate(spec.mu, spec.sigma))
        else:
            if not self._samples:
                raise ValueError("empirical latency requires empirical_path")
            value = self._random.choice(self._samples)
        if value < 0:
            raise ValueError("latency must be non-negative")
        return value


@dataclass(slots=True)
class OrderedLatencyChannel:
    sampler: LatencySampler
    last_arrival_ns: int = 0

    def arrival(self, send_ns: int) -> int:
        self.last_arrival_ns = max(self.last_arrival_ns, send_ns + self.sampler.sample())
        return self.last_arrival_ns
