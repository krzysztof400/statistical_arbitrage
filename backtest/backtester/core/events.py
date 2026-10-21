from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Event:
    time_ns: int
    sequence: int
    kind: str
    payload: Any = None


class EventQueue:
    """Stable event queue ordered by exchange time and insertion sequence."""

    def __init__(self) -> None:
        self._heap: list[tuple[int, int, Event]] = []
        self._sequence = 0

    def push(self, time_ns: int, kind: str, payload: Any = None) -> Event:
        if time_ns < 0:
            raise ValueError("event time must be non-negative")
        event = Event(time_ns, self._sequence, kind, payload)
        self._sequence += 1
        heapq.heappush(self._heap, (event.time_ns, event.sequence, event))
        return event

    def pop(self) -> Event:
        if not self._heap:
            raise IndexError("pop from empty event queue")
        return heapq.heappop(self._heap)[2]

    def __bool__(self) -> bool:
        return bool(self._heap)

    def __len__(self) -> int:
        return len(self._heap)


@dataclass(slots=True)
class VirtualClock:
    now_ns: int = 0

    def advance_to(self, time_ns: int) -> None:
        if time_ns < self.now_ns:
            raise ValueError("virtual clock cannot move backwards")
        self.now_ns = time_ns
