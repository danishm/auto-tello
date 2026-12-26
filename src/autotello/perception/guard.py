"""Limits forward flight by the free path ahead. It sees only what the camera sees: forward."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import replace

from ..control.arbiter import Sticks
from .eyes import Reading

STALE_S = 0.8  # picture age, including the ~0.15 s the model needs
STICK_PER_METRE = 35  # forward stick allowed per metre beyond the stopping distance

CLEAR, SLOW, STOP, BLIND = "clear", "slow", "stop", "blind"


class Guard:
    def __init__(self, stop_m: float, clock=time.monotonic):
        self.stop_m, self._clock = stop_m, clock
        self.enabled = True
        self._history: deque[Reading] = deque(maxlen=3)

    def see(self, reading: Reading | None) -> None:
        if reading and (not self._history or reading is not self._history[-1]):
            self._history.append(reading)

    @property
    def distance(self) -> float | None:
        """Free path in metres, or None if unknown or out of date.

        A shorter distance counts at once, a longer one only when a second picture agrees.
        """
        if not self._history or self._clock() - self._history[-1].seen_at > STALE_S:
            return None
        newest = self._history[-1].ahead
        if newest is None:
            return None
        known = sorted(r.ahead for r in self._history if r.ahead is not None)
        return min(newest, known[len(known) // 2])

    def allowed(self) -> int:
        """The most forward stick, in percent, that is acceptable now."""
        distance = self.distance
        if distance is None:
            return 0
        return max(0, min(100, round((distance - self.stop_m) * STICK_PER_METRE)))

    def limit(self, sticks: Sticks) -> tuple[Sticks, str]:
        """(sticks to use, what the guard is doing about them)."""
        if sticks.ahead <= 0:
            return sticks, CLEAR
        allowed = self.allowed()
        if sticks.ahead <= allowed:
            return sticks, CLEAR
        if self.distance is None:
            return replace(sticks, ahead=0), BLIND
        return replace(sticks, ahead=allowed), SLOW if allowed else STOP
